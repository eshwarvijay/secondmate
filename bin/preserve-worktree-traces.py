#!/usr/bin/env python3
"""preserve-worktree-traces.py -- lock-free pre-teardown trace preservation for linked git worktrees.

  preserve-worktree-traces.py --repo <primary> --worktree <wt>
                              [--out-dir DIR] [--funes-home DIR]
                              [--claude-dir DIR] [--pi-dir DIR] [--gemini-dir DIR]
                              [--keep-live-cwd] [--force] [--json]
  preserve-worktree-traces.py selfcheck | --selfcheck

Runs immediately BEFORE `herdr worktree remove` / `git worktree remove` (strictly after Phase 1
merge + clean-tree verification passes) when `SM_FUNES_MEMORY=1` (or `--force`):
  1. Converts native Claude, Pi, and Antigravity (`agy`) transcripts whose recorded `cwd` lies
     canonically inside `<wt>` into strict funes format-1 `.funes.jsonl` files under
     `<git-common-dir>/secondmate-funes-traces/` (`0700` dir, `0600` files) with `"cwd"` rewritten
     to `<primary>` so `funes` resolves `Chunk.repo` accurately even after `<wt>` is deleted.
  2. Atomically rewrites `"cwd"` from `<wt>` (or subdirectories of `<wt>`) to `<primary>` inside
     pending `$FUNES_HOME/spool/{claude,pi,agy}/*.funes.jsonl` files, preserving original mtimes and
     using non-`.jsonl` temp files (`O_NOFOLLOW`, `0600`, `os.replace`) so concurrent `funes index`
     never observes a non-turns `.jsonl` file or resolves a deleted worktree to `repo = ""`.

Zero network, zero `MemoryLock`, zero embedder load, stdlib-only (<100ms).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import datetime as dt
import errno
import hashlib
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

FORMAT_VERSION = 1
MAX_TRANSCRIPT_BYTES = 64 * 1024 * 1024
MAX_CWD_FILE_BYTES = 4096
MAX_FALLBACK_SCAN_FILES = 1000
HEADER_PEEK_MAX_BYTES = 256 * 1024
HEADER_PEEK_CHUNK_BYTES = 65536
HEADER_PEEK_MAX_LINES = 32

_AGY_SURFACES = ("antigravity-cli", "antigravity", "antigravity-ide")
_HARNESS_SPOOLS = ("claude", "pi", "agy")
_AGY_SID_RE = re.compile(r"\A[A-Za-z0-9._-]{1,128}\Z")
_AGY_USER_REQ_RE = re.compile(r"<USER_REQUEST>\r?\n?([\s\S]*?)\r?\n?</USER_REQUEST>")
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HARNESS_ID_RE = re.compile(r"\A[a-z0-9_-]+\Z")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_RFC3339_RE = re.compile(
    r"\A(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(?:([Zz])|([+-])(\d{2}):(\d{2}))\Z"
)
_STRICT_UTC_Z_RE = re.compile(
    r"\A(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?Z\Z"
)
_UNICODE_WS_RE = re.compile(
    r"\A[\t\n\x0b\x0c\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*\Z"
)
_UNICODE_TRIM_RE = re.compile(
    r"^[\t\n\x0b\x0c\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|"
    r"[\t\n\x0b\x0c\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$"
)
_ALLOWED_TURN_KEYS = {
    "format",
    "session_id",
    "cwd",
    "turn_uuid",
    "parent_uuid",
    "seq",
    "ts",
    "role",
    "model",
    "blocks",
    "harness",
}
_ALLOWED_BLOCK_KEYS = {"block_type", "text", "tool_name", "tool_use_id", "is_error"}
_ALLOWED_BLOCK_TYPES = {"text", "thinking", "tool_use", "tool_result"}


class PreserveError(Exception):
    """Fail-closed validation refusal."""


def _is_blank(s: str) -> bool:
    return bool(_UNICODE_WS_RE.match(s))


def _rust_trim(s: str) -> str:
    return _UNICODE_TRIM_RE.sub("", s)


def _has_lone_surrogate(val: Any) -> bool:
    if isinstance(val, str):
        return bool(_SURROGATE_RE.search(val))
    if isinstance(val, list):
        return any(_has_lone_surrogate(x) for x in val)
    if isinstance(val, dict):
        return any(_has_lone_surrogate(k) or _has_lone_surrogate(v) for k, v in val.items())
    return False


def _sanitize_colon_free(raw: str, fallback_seed: str, max_len: int = 120) -> str:
    cleaned = raw.replace(":", "_").strip()
    if not cleaned:
        cleaned = hashlib.sha256(fallback_seed.encode("utf-8", errors="replace")).hexdigest()[:16]
    if len(cleaned) > max_len:
        digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:12]
        cleaned = f"{cleaned[: max_len - 13]}-{digest}"
    return cleaned


def _safe_filename_stem(raw: str) -> str:
    cleaned = _SAFE_STEM_RE.sub("_", raw).strip("._-")
    if not cleaned:
        cleaned = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    if len(cleaned) > 100:
        digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:12]
        cleaned = f"{cleaned[:87]}-{digest}"
    return cleaned


def _format_utc_dt(d: dt.datetime, frac: Optional[str] = None) -> str:
    base = f"{d.year:04d}-{d.month:02d}-{d.day:02d}T{d.hour:02d}:{d.minute:02d}:{d.second:02d}"
    return f"{base}.{frac}Z" if frac else f"{base}Z"


def _format_epoch_utc(epoch_sec: float) -> str:
    stamp = dt.datetime.fromtimestamp(max(0.0, epoch_sec), tz=dt.timezone.utc)
    return _format_utc_dt(stamp)


def _parse_rfc3339_to_utc(raw: str) -> Optional[str]:
    """Strictly parse RFC 3339 timestamps with 1-9 fractional digits across Python 3.9+."""
    m = _RFC3339_RE.match(raw)
    if not m:
        return None
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    frac = m.group(7)
    z_tok = m.group(8)
    sign_tok, off_h_s, off_m_s = m.group(9), m.group(10), m.group(11)
    if hour > 23 or minute > 59 or second > 60:
        return None
    clamped_sec = 59 if second == 60 else second
    try:
        base_dt = dt.datetime(year, month, day, hour, minute, clamped_sec, tzinfo=dt.timezone.utc)
    except ValueError:
        return None
    if z_tok is not None:
        return _format_utc_dt(base_dt, frac)
    off_h = int(off_h_s)
    off_m = int(off_m_s)
    if off_h > 23 or off_m > 59:
        return None
    offset_mins = off_h * 60 + off_m
    if sign_tok == "+":
        offset_mins = -offset_mins
    try:
        utc_dt = base_dt + dt.timedelta(minutes=offset_mins)
    except OverflowError:
        return None
    if utc_dt.year < 1 or utc_dt.year > 9999:
        return None
    return _format_utc_dt(utc_dt, frac)


def _is_valid_strict_utc_z(ts: str) -> bool:
    m = _STRICT_UTC_Z_RE.match(ts)
    if not m:
        return False
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    if hour > 23 or minute > 59 or second > 59:
        return False
    try:
        dt.date(year, month, day)
    except ValueError:
        return False
    return True


def _normalize_rfc3339_utc(raw_ts: Any, fallback_utc: str) -> str:
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        # Pre-v2 pi transcripts wrote epoch milliseconds.
        sec = float(raw_ts) / 1000.0 if raw_ts > 1e11 else float(raw_ts)
        try:
            stamp = dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc)
            ms = stamp.microsecond // 1000
            return _format_utc_dt(stamp, f"{ms:03d}" if ms else None)
        except (OSError, OverflowError, ValueError):
            return fallback_utc

    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return fallback_utc

    parsed_utc = _parse_rfc3339_to_utc(raw_ts.strip())
    return parsed_utc if parsed_utc is not None else fallback_utc


def _check_path_no_symlinks(base: pathlib.Path, raw_target: pathlib.Path, label: str) -> None:
    """Walk every existing component along `raw_target` with os.lstat, refusing symlinks
    or non-directory ancestors while tolerating macOS root aliases (/var, /tmp, /etc).
    """
    if not raw_target.is_absolute():
        cur = pathlib.Path(os.path.realpath(str(base)))
        parts = raw_target.parts
    else:
        cur = pathlib.Path(raw_target.anchor)
        parts = raw_target.parts[1:]

    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            continue
        cur = cur / part
        try:
            st = os.lstat(str(cur))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise PreserveError(f"cannot inspect {label} component {cur}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            if (
                sys.platform == "darwin"
                and str(cur) in ("/var", "/tmp", "/etc")
                and os.readlink(str(cur)) == f"private/{cur.name}"
            ):
                continue
            raise PreserveError(f"refusing symlink in {label} path: {cur}")
        if not stat.S_ISDIR(st.st_mode):
            raise PreserveError(f"refusing non-directory in {label} path: {cur}")


def _git_env() -> Dict[str, str]:
    env = os.environ.copy()
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"):
        env.pop(k, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def _git(repo_dir: str, *args: str) -> Tuple[int, bytes, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", repo_dir, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
            capture_output=True,
            env=_git_env(),
            timeout=15,
        )
        return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", errors="replace").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, b"", str(exc)


def _verify_linked_worktree(raw_repo: str, raw_wt: str) -> Tuple[str, str, str]:
    """Verify `--repo` is primary checkout and `--worktree` is strictly a linked worktree of it.

    Returns `(primary_real, wt_real, common_dir_real)`.
    """
    for label, val in (("--repo", raw_repo), ("--worktree", raw_wt)):
        if not val or "\x00" in val or any(ord(c) < 0x20 for c in val):
            raise PreserveError(f"invalid {label}: {val!r}")

    caller_cwd = pathlib.Path(os.path.realpath(str(pathlib.Path.cwd())))
    repo_p = pathlib.Path(raw_repo)
    wt_p = pathlib.Path(raw_wt)
    _check_path_no_symlinks(caller_cwd, repo_p, "--repo")
    _check_path_no_symlinks(caller_cwd, wt_p, "--worktree")

    repo_abs = pathlib.Path(os.path.abspath(str(repo_p if repo_p.is_absolute() else (caller_cwd / repo_p))))
    wt_abs = pathlib.Path(os.path.abspath(str(wt_p if wt_p.is_absolute() else (caller_cwd / wt_p))))
    _check_path_no_symlinks(caller_cwd, repo_abs, "--repo")
    _check_path_no_symlinks(caller_cwd, wt_abs, "--worktree")

    try:
        st_repo = os.lstat(str(repo_abs))
        st_wt = os.lstat(str(wt_abs))
    except OSError as exc:
        raise PreserveError(f"cannot stat --repo or --worktree: {exc}") from exc
    if not stat.S_ISDIR(st_repo.st_mode):
        raise PreserveError(f"--repo is not a directory: {raw_repo}")
    if not stat.S_ISDIR(st_wt.st_mode):
        raise PreserveError(f"--worktree is not a directory: {raw_wt}")

    primary_real = os.path.realpath(str(repo_abs))
    wt_real = os.path.realpath(str(wt_abs))
    if primary_real == wt_real:
        raise PreserveError("--worktree cannot be the primary checkout (--repo)")

    rc1, p_top_b, err1 = _git(primary_real, "rev-parse", "--show-toplevel")
    rc2, p_gd_b, _ = _git(primary_real, "rev-parse", "--absolute-git-dir")
    rc3, p_cd_b, _ = _git(primary_real, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc1 != 0 or rc2 != 0 or rc3 != 0:
        raise PreserveError(f"cannot resolve git primary repo {raw_repo}: {err1}")
    p_top = os.path.realpath(p_top_b.decode("utf-8", errors="strict").strip())
    p_gd = os.path.realpath(p_gd_b.decode("utf-8", errors="strict").strip())
    p_cd = os.path.realpath(p_cd_b.decode("utf-8", errors="strict").strip())
    if p_top != primary_real or p_gd != p_cd:
        raise PreserveError(f"--repo must be the primary checkout root (got {raw_repo})")

    rc4, w_top_b, err4 = _git(wt_real, "rev-parse", "--show-toplevel")
    rc5, w_gd_b, _ = _git(wt_real, "rev-parse", "--absolute-git-dir")
    rc6, w_cd_b, _ = _git(wt_real, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc4 != 0 or rc5 != 0 or rc6 != 0:
        raise PreserveError(f"cannot resolve git worktree {raw_wt}: {err4}")
    w_top = os.path.realpath(w_top_b.decode("utf-8", errors="strict").strip())
    w_gd = os.path.realpath(w_gd_b.decode("utf-8", errors="strict").strip())
    w_cd = os.path.realpath(w_cd_b.decode("utf-8", errors="strict").strip())

    if w_top != wt_real:
        raise PreserveError(f"--worktree must be the root of a linked worktree (got {raw_wt})")
    if w_cd != p_cd:
        raise PreserveError(f"--worktree {raw_wt} does not belong to repository {raw_repo}")
    if w_gd == w_cd:
        raise PreserveError(f"--worktree {raw_wt} is the primary checkout, not a linked worktree")

    rc_wl, wl_out, err_wl = _git(primary_real, "worktree", "list", "--porcelain", "-z")
    if rc_wl != 0:
        raise PreserveError(f"git worktree list failed: {err_wl}")
    registered_wts: Set[str] = set()
    for token in wl_out.split(b"\0"):
        if token.startswith(b"worktree "):
            p_raw = token[len(b"worktree ") :].decode("utf-8", errors="surrogateescape")
            registered_wts.add(os.path.realpath(p_raw))
    if wt_real not in registered_wts:
        raise PreserveError(f"--worktree {raw_wt} is not a registered worktree of {raw_repo}")

    return primary_real, wt_real, p_cd


def _cwd_matches_wt(raw_cwd: Any, wt_real: str) -> bool:
    if not isinstance(raw_cwd, str) or not raw_cwd or not os.path.isabs(raw_cwd):
        return False
    if "\x00" in raw_cwd or any(ord(c) < 0x20 for c in raw_cwd):
        return False
    try:
        resolved = os.path.realpath(raw_cwd)
        return os.path.commonpath([resolved, wt_real]) == wt_real
    except (ValueError, OSError):
        return False


def _open_regular_nofollow(path: pathlib.Path, max_bytes: int) -> Optional[Tuple[bytes, os.stat_result]]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks: List[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                return None
            chunks.append(buf)
        return b"".join(chunks), st
    except OSError:
        return None
    finally:
        os.close(fd)


def _split_jsonl_lines(text: str) -> List[str]:
    """Split strictly on `\\n` (stripping optional trailing `\\r`), NEVER Unicode line separators."""
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [p[:-1] if p.endswith("\r") else p for p in parts]


def _extract_cwd_from_json_line(raw_line: bytes) -> Optional[str]:
    if raw_line.endswith(b"\r"):
        raw_line = raw_line[:-1]
    if b'"cwd"' not in raw_line:
        return None
    s = raw_line.decode("utf-8", errors="replace").strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        return None
    if isinstance(obj, dict):
        cwd = obj.get("cwd")
        if isinstance(cwd, str):
            return cwd
        payload = obj.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("cwd"), str):
            return payload["cwd"]
    return None


def _peek_first_cwd(path: pathlib.Path) -> Optional[str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_TRANSCRIPT_BYTES:
            return None
        buf = b""
        total_read = 0
        lines_seen = 0
        while total_read < HEADER_PEEK_MAX_BYTES and lines_seen < HEADER_PEEK_MAX_LINES:
            to_read = min(HEADER_PEEK_CHUNK_BYTES, HEADER_PEEK_MAX_BYTES - total_read)
            chunk = os.read(fd, to_read)
            if not chunk:
                break
            total_read += len(chunk)
            buf += chunk
            while b"\n" in buf and lines_seen < HEADER_PEEK_MAX_LINES:
                raw_line, buf = buf.split(b"\n", 1)
                lines_seen += 1
                found = _extract_cwd_from_json_line(raw_line)
                if found is not None:
                    return found
        if buf and lines_seen < HEADER_PEEK_MAX_LINES:
            found = _extract_cwd_from_json_line(buf)
            if found is not None:
                return found
    except OSError:
        return None
    finally:
        os.close(fd)
    return None


def _parse_jsonl_objects(raw: bytes) -> List[Dict[str, Any]]:
    text = raw.decode("utf-8", errors="replace")
    records: List[Dict[str, Any]] = []
    for raw_line in _split_jsonl_lines(text):
        line = _rust_trim(raw_line)
        if not line:
            continue
        try:
            val = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(val, dict):
            continue
        if _has_lone_surrogate(val):
            continue
        records.append(val)
    return records


def _validate_turn(turn: Dict[str, Any]) -> None:
    extra_keys = set(turn.keys()) - _ALLOWED_TURN_KEYS
    if extra_keys:
        raise PreserveError(f"unexpected Turn keys: {sorted(extra_keys)}")
    if turn.get("format") != FORMAT_VERSION:
        raise PreserveError(f"invalid Turn format: {turn.get('format')!r}")
    for key in ("session_id", "turn_uuid"):
        val = turn.get(key)
        if not isinstance(val, str) or not val or ":" in val:
            raise PreserveError(f"invalid {key}: {val!r}")
    if not isinstance(turn.get("seq"), int) or isinstance(turn.get("seq"), bool):
        raise PreserveError("invalid seq")
    ts = turn.get("ts")
    if not isinstance(ts, str) or not _is_valid_strict_utc_z(ts):
        raise PreserveError(f"invalid ts: {ts!r}")
    harness = turn.get("harness")
    if not isinstance(harness, str) or not _HARNESS_ID_RE.match(harness):
        raise PreserveError(f"invalid harness: {harness!r}")
    role = turn.get("role")
    if not isinstance(role, str) or not role:
        raise PreserveError(f"invalid role: {role!r}")
    if "model" in turn:
        m = turn["model"]
        if not isinstance(m, str) or not m.strip():
            raise PreserveError(f"invalid model: {m!r}")
    blocks = turn.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        raise PreserveError("Turn blocks must be non-empty")
    for blk in blocks:
        if not isinstance(blk, dict):
            raise PreserveError("Block must be dict")
        b_extra = set(blk.keys()) - _ALLOWED_BLOCK_KEYS
        if b_extra:
            raise PreserveError(f"unexpected Block keys: {sorted(b_extra)}")
        if blk.get("block_type") not in _ALLOWED_BLOCK_TYPES:
            raise PreserveError(f"invalid block_type: {blk.get('block_type')!r}")
        if not isinstance(blk.get("text"), str):
            raise PreserveError("Block text must be string")
        if "is_error" in blk and not isinstance(blk["is_error"], bool):
            raise PreserveError("Block is_error must be bool")


def _flatten_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(item["text"] if isinstance(item.get("text"), str) else "")
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def _convert_claude_records(
    records: List[Dict[str, Any]],
    raw_stem: str,
    wt_real: str,
    primary_real: str,
    fallback_utc: str,
) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
    first_cwd: Optional[str] = None
    for rec in records:
        c = rec.get("cwd")
        if isinstance(c, str):
            first_cwd = c
            break
    if not _cwd_matches_wt(first_cwd, wt_real):
        return None

    sid = _sanitize_colon_free(raw_stem, raw_stem)
    asked_ids: Set[str] = set()
    for rec in records:
        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") == "AskUserQuestion":
                tid = item.get("id")
                if isinstance(tid, str):
                    asked_ids.add(tid)

    raw_turns: List[Dict[str, Any]] = []
    for rec_idx, rec in enumerate(records):
        rt = rec.get("type")
        rt_s = rt if isinstance(rt, str) else ""
        role: Optional[str] = None
        content: Any = None
        answered = False

        if rt_s in ("user", "assistant"):
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            m_content = msg.get("content")
            is_harness_written = False
            if rt_s == "user":
                origin = rec.get("origin") if isinstance(rec.get("origin"), dict) else {}
                o_kind = origin.get("kind") if isinstance(origin.get("kind"), str) else ""
                if rec.get("isMeta") is True or rec.get("isCompactSummary") is True:
                    is_harness_written = True
                elif o_kind and o_kind != "human":
                    is_harness_written = True
                elif isinstance(m_content, str) and m_content.startswith("[Request interrupted"):
                    is_harness_written = True
                elif isinstance(m_content, list) and len(m_content) > 0 and all(
                    isinstance(x, dict)
                    and x.get("type") == "text"
                    and isinstance(x.get("text"), str)
                    and x["text"].startswith("[Request interrupted")
                    for x in m_content
                ):
                    is_harness_written = True

            is_synthetic = rt_s == "assistant" and (
                rec.get("isApiErrorMessage") is True or msg.get("model") == "<synthetic>"
            )
            if is_harness_written or is_synthetic:
                role = "system"
            else:
                m_role = msg.get("role")
                role = m_role if isinstance(m_role, str) and m_role else rt_s
            content = m_content
            tur = rec.get("toolUseResult") if isinstance(rec.get("toolUseResult"), dict) else {}
            answers = tur.get("answers") if isinstance(tur.get("answers"), dict) else {}
            answered = len(answers) > 0
        elif rt_s == "attachment":
            att = rec.get("attachment") if isinstance(rec.get("attachment"), dict) else {}
            att_origin = att.get("origin")
            origin_ok = att_origin is None or (
                isinstance(att_origin, dict) and att_origin.get("kind") == "human"
            )
            if att.get("type") == "queued_command" and att.get("commandMode") == "prompt" and origin_ok:
                role = "user"
                content = att.get("prompt")

        if role is None:
            continue

        blocks: List[Dict[str, Any]] = []
        if isinstance(content, str):
            if not _is_blank(content):
                blocks.append({"block_type": "text", "text": content})
        elif isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                btype = item.get("type") if isinstance(item.get("type"), str) else ""
                if btype == "text":
                    txt = item.get("text") if isinstance(item.get("text"), str) else ""
                    if not _is_blank(txt):
                        blocks.append({"block_type": "text", "text": txt})
                elif btype == "thinking":
                    th = item.get("thinking") if isinstance(item.get("thinking"), str) else ""
                    if not _is_blank(th):
                        blocks.append({"block_type": "thinking", "text": th})
                elif btype == "tool_use":
                    inp = item["input"] if "input" in item else {}
                    blk: Dict[str, Any] = {
                        "block_type": "tool_use",
                        "text": json.dumps(inp, ensure_ascii=False, separators=(",", ":")),
                    }
                    if isinstance(item.get("name"), str):
                        blk["tool_name"] = item["name"]
                    if isinstance(item.get("id"), str):
                        blk["tool_use_id"] = item["id"]
                    blocks.append(blk)
                elif btype == "tool_result":
                    rtxt = _flatten_tool_result_text(item.get("content") if "content" in item else None)
                    is_err = item.get("is_error") is True
                    if is_err and _is_blank(rtxt):
                        rtxt = "[error]"
                    if not _is_blank(rtxt):
                        tuid = item.get("tool_use_id") if isinstance(item.get("tool_use_id"), str) else None
                        if answered and tuid is not None and tuid in asked_ids and not is_err:
                            blocks.append({"block_type": "text", "text": rtxt})
                        else:
                            rblk: Dict[str, Any] = {"block_type": "tool_result", "text": rtxt}
                            if tuid is not None:
                                rblk["tool_use_id"] = tuid
                            if is_err:
                                rblk["is_error"] = True
                            blocks.append(rblk)

        if not blocks:
            continue

        if role == "user" and any(b["block_type"] == "tool_result" for b in blocks):
            role = "tool"

        raw_uuid = rec.get("uuid") if isinstance(rec.get("uuid"), str) and rec.get("uuid") else f"{sid}-turn-{rec_idx}"
        turn_uuid = _sanitize_colon_free(raw_uuid, f"{sid}:{rec_idx}")
        turn_obj: Dict[str, Any] = {
            "format": FORMAT_VERSION,
            "session_id": sid,
            "cwd": primary_real,
            "turn_uuid": turn_uuid,
        }
        parent_uuid = rec.get("parentUuid")
        if isinstance(parent_uuid, str) and parent_uuid:
            turn_obj["parent_uuid"] = parent_uuid
        turn_obj["seq"] = 0
        turn_obj["ts"] = _normalize_rfc3339_utc(rec.get("timestamp"), fallback_utc)
        turn_obj["role"] = role
        turn_obj["blocks"] = blocks
        turn_obj["harness"] = "claude"
        raw_turns.append(turn_obj)

    if not raw_turns:
        return None

    tool_names_by_id: Dict[str, str] = {}
    for t in raw_turns:
        for b in t["blocks"]:
            if b["block_type"] == "tool_use" and "tool_use_id" in b and "tool_name" in b:
                tool_names_by_id[b["tool_use_id"]] = b["tool_name"]

    for seq_idx, t in enumerate(raw_turns):
        t["seq"] = seq_idx
        for b in t["blocks"]:
            if b["block_type"] == "tool_result" and "tool_use_id" in b:
                resolved_name = tool_names_by_id.get(b["tool_use_id"])
                if resolved_name is not None:
                    b["tool_name"] = resolved_name
        _validate_turn(t)

    return sid, raw_turns


def _convert_pi_records(
    records: List[Dict[str, Any]],
    raw_stem: str,
    wt_real: str,
    primary_real: str,
    fallback_utc: str,
) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
    header_cwd: Optional[str] = None
    for rec in records:
        if rec.get("type") == "session" and isinstance(rec.get("cwd"), str):
            header_cwd = rec["cwd"]
            break
    if not _cwd_matches_wt(header_cwd, wt_real):
        return None

    sid = _sanitize_colon_free(raw_stem, raw_stem)
    turns: List[Dict[str, Any]] = []
    seq = 0

    for rec_idx, rec in enumerate(records):
        if rec.get("type") != "message":
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue
        native_role = msg.get("role") if isinstance(msg.get("role"), str) else ""
        content = msg.get("content")
        blocks: List[Dict[str, Any]] = []

        if native_role == "user" and isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    txt = part.get("text") if isinstance(part.get("text"), str) else ""
                    if not _is_blank(txt):
                        blocks.append({"block_type": "text", "text": txt})
        elif native_role == "assistant" and isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "thinking":
                    th = part.get("thinking") if isinstance(part.get("thinking"), str) else ""
                    if not _is_blank(th):
                        blocks.append({"block_type": "thinking", "text": th})
                elif ptype == "text":
                    txt = part.get("text") if isinstance(part.get("text"), str) else ""
                    if not _is_blank(txt):
                        blocks.append({"block_type": "text", "text": txt})
                elif ptype == "toolCall":
                    args_val = part["arguments"] if "arguments" in part else {}
                    blk: Dict[str, Any] = {
                        "block_type": "tool_use",
                        "text": json.dumps(args_val, ensure_ascii=False, separators=(",", ":")),
                    }
                    if isinstance(part.get("name"), str):
                        blk["tool_name"] = part["name"]
                    if isinstance(part.get("id"), str):
                        blk["tool_use_id"] = part["id"]
                    blocks.append(blk)
        elif native_role == "toolResult":
            rtxt = _flatten_tool_result_text(content)
            is_err = (
                msg.get("isError") is True
                or msg.get("is_error") is True
                or rec.get("isError") is True
                or (
                    isinstance(content, list)
                    and any(
                        isinstance(part, dict)
                        and (part.get("isError") is True or part.get("is_error") is True)
                        for part in content
                    )
                )
            )
            if is_err and _is_blank(rtxt):
                rtxt = "[error]"
            if not _is_blank(rtxt):
                rblk: Dict[str, Any] = {"block_type": "tool_result", "text": rtxt}
                if isinstance(msg.get("toolName"), str):
                    rblk["tool_name"] = msg["toolName"]
                if isinstance(msg.get("toolCallId"), str):
                    rblk["tool_use_id"] = msg["toolCallId"]
                if is_err:
                    rblk["is_error"] = True
                blocks.append(rblk)

        if not blocks:
            continue

        raw_id = rec.get("id") if isinstance(rec.get("id"), str) and rec.get("id") else f"{sid}-turn-{rec_idx}"
        turn: Dict[str, Any] = {
            "format": FORMAT_VERSION,
            "session_id": sid,
            "cwd": primary_real,
            "turn_uuid": _sanitize_colon_free(raw_id, f"{sid}:{rec_idx}"),
        }
        parent = rec.get("parentId")
        if isinstance(parent, str) and parent:
            turn["parent_uuid"] = parent
        turn["seq"] = seq
        seq += 1
        turn["ts"] = _normalize_rfc3339_utc(rec.get("timestamp"), fallback_utc)
        turn["role"] = "tool" if native_role == "toolResult" else native_role
        turn["blocks"] = blocks
        turn["harness"] = "pi"
        _validate_turn(turn)
        turns.append(turn)

    if not turns:
        return None
    return sid, turns


def _agy_step_text(step: Dict[str, Any]) -> Optional[str]:
    for key in ("content", "error"):
        val = step.get(key)
        if isinstance(val, str) and not _is_blank(val):
            return val
    err = step.get("error")
    if isinstance(err, dict) and err:
        return json.dumps(err, ensure_ascii=False, separators=(",", ":"))
    return None


def _agy_step_is_error(step: Dict[str, Any]) -> bool:
    if step.get("is_error") is True or step.get("isError") is True:
        return True
    err = step.get("error")
    if isinstance(err, str) and not _is_blank(err):
        return True
    if isinstance(err, dict) and bool(err):
        return True
    status = step.get("status")
    if isinstance(status, str) and status.strip().upper() in (
        "ERROR",
        "FAILED",
        "FAILURE",
        "CANCELED",
        "CANCELLED",
    ):
        return True
    return False


def _convert_agy_records(
    records: List[Dict[str, Any]],
    sid: str,
    primary_real: str,
    fallback_utc: str,
) -> Optional[List[Dict[str, Any]]]:
    steps = [
        r
        for r in records
        if isinstance(r.get("step_index"), int) and not isinstance(r.get("step_index"), bool)
    ]
    if not steps:
        return None

    pending: Dict[str, Optional[str]] = {}
    staged: List[Tuple[Dict[str, Any], str, List[Dict[str, Any]]]] = []

    for step in steps:
        step_idx = step["step_index"]
        k = str(step_idx)
        pending_tool = pending.pop(k, None)
        stype = step.get("type") if isinstance(step.get("type"), str) else None

        if stype == "USER_INPUT":
            role = "user" if step.get("source") == "USER_EXPLICIT" else "system"
            blocks: List[Dict[str, Any]] = []
            raw_c = step.get("content")
            if isinstance(raw_c, str):
                m = _AGY_USER_REQ_RE.search(raw_c)
                req = m.group(1) if m else raw_c
                if not _is_blank(req):
                    blocks.append({"block_type": "text", "text": req})
            staged.append((step, role, blocks))
        elif stype == "PLANNER_RESPONSE":
            tcalls = step.get("tool_calls")
            if isinstance(tcalls, list):
                tc_objs = [tc for tc in tcalls if isinstance(tc, dict)]
                for offset, tc in enumerate(tc_objs):
                    tname = tc.get("name") if isinstance(tc.get("name"), str) else None
                    pending[str(step_idx + 1 + offset)] = tname
            blocks = []
            th = step.get("thinking")
            if isinstance(th, str) and not _is_blank(th):
                blocks.append({"block_type": "thinking", "text": th})
            cnt = step.get("content")
            if isinstance(cnt, str) and not _is_blank(cnt):
                blocks.append({"block_type": "text", "text": cnt})
            if isinstance(tcalls, list):
                for tc in tcalls:
                    if not isinstance(tc, dict):
                        continue
                    blk: Dict[str, Any] = {
                        "block_type": "tool_use",
                        "text": json.dumps(tc.get("args"), ensure_ascii=False, separators=(",", ":")),
                    }
                    if isinstance(tc.get("name"), str):
                        blk["tool_name"] = tc["name"]
                    blocks.append(blk)
            staged.append((step, "assistant", blocks))
        elif stype == "GENERIC":
            stxt = _agy_step_text(step)
            is_err = _agy_step_is_error(step)
            if is_err and stxt is None:
                stxt = "[error]"
            blocks = []
            if stxt is not None:
                blk = {"block_type": "tool_result", "text": stxt}
                if pending_tool is not None:
                    blk["tool_name"] = pending_tool
                if is_err:
                    blk["is_error"] = True
                blocks.append(blk)
            staged.append((step, "tool", blocks))
        else:
            stxt = _agy_step_text(step)
            blocks = [{"block_type": "text", "text": stxt}] if stxt is not None else []
            staged.append((step, "system", blocks))

    seen_counts: Dict[str, int] = {}
    turns: List[Dict[str, Any]] = []
    for step, role, blocks in staged:
        if not blocks:
            continue
        k = str(step["step_index"])
        n = seen_counts.get(k, 0) + 1
        seen_counts[k] = n
        turn_uuid = f"{sid}-{k}" if n == 1 else f"{sid}-{k}-{n}"
        turn: Dict[str, Any] = {
            "format": FORMAT_VERSION,
            "session_id": sid,
            "cwd": primary_real,
            "turn_uuid": turn_uuid,
            "seq": len(turns),
            "ts": _normalize_rfc3339_utc(step.get("created_at"), fallback_utc),
            "role": role,
            "blocks": blocks,
            "harness": "agy",
        }
        _validate_turn(turn)
        turns.append(turn)

    return turns if turns else None


def _is_real_dir(path: pathlib.Path) -> bool:
    try:
        st = os.lstat(str(path))
        return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
    except OSError:
        return False


def _wt_path_variants(wt_real: str, raw_wt: str) -> Set[str]:
    candidates = {wt_real, os.path.abspath(raw_wt)}
    for prefix_a, prefix_b in (("/private/var/", "/var/"), ("/private/tmp/", "/tmp/")):
        for c in list(candidates):
            if c.startswith(prefix_a):
                candidates.add(prefix_b + c[len(prefix_a) :])
            elif c.startswith(prefix_b):
                candidates.add(prefix_a + c[len(prefix_b) :])
    return candidates


def _munge_claude_variants(wt_real: str, raw_wt: str) -> Set[str]:
    out: Set[str] = set()
    for c in _wt_path_variants(wt_real, raw_wt):
        m = re.sub(r"[^A-Za-z0-9]", "-", c.strip())
        if m.strip("-"):
            out.add(m)
    return out


def _munge_pi_variants(wt_real: str, raw_wt: str) -> Set[str]:
    out: Set[str] = set()
    for c in _wt_path_variants(wt_real, raw_wt):
        core = re.sub(r"[/\\:]", "-", c.strip().lstrip("/\\"))
        if core.strip("-"):
            out.add(core)
    return out


def _iter_claude_session_files(proj_dir: pathlib.Path) -> List[pathlib.Path]:
    found: List[pathlib.Path] = []
    if not _is_real_dir(proj_dir):
        return found
    try:
        with os.scandir(str(proj_dir)) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return found

    for ent in entries:
        try:
            if ent.is_symlink():
                continue
            if ent.is_file(follow_symlinks=False) and ent.name.endswith(".jsonl") and ent.name != "journal.jsonl":
                found.append(pathlib.Path(ent.path))
            elif ent.is_dir(follow_symlinks=False):
                subagents = pathlib.Path(ent.path) / "subagents"
                if _is_real_dir(subagents):
                    with os.scandir(str(subagents)) as sit:
                        for sent in sorted(sit, key=lambda e: e.name):
                            if (
                                not sent.is_symlink()
                                and sent.is_file(follow_symlinks=False)
                                and sent.name.endswith(".jsonl")
                                and sent.name != "journal.jsonl"
                            ):
                                found.append(pathlib.Path(sent.path))
        except OSError:
            continue
    return found


def _discover_claude_transcripts(claude_dir: pathlib.Path, wt_real: str, raw_wt: str) -> List[pathlib.Path]:
    projects_dir = claude_dir / "projects"
    if not _is_real_dir(claude_dir) or not _is_real_dir(projects_dir):
        return []

    munged_prefixes = _munge_claude_variants(wt_real, raw_wt)
    matched: List[pathlib.Path] = []
    seen_paths: Set[str] = set()
    fallback_dirs: List[Tuple[int, str, pathlib.Path]] = []

    try:
        with os.scandir(str(projects_dir)) as it:
            p_entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return []

    for ent in p_entries:
        try:
            if ent.is_symlink() or not ent.is_dir(follow_symlinks=False):
                continue
            st_dir = ent.stat(follow_symlinks=False)
        except OSError:
            continue
        pdir = pathlib.Path(ent.path)
        if any(ent.name == mp or ent.name.startswith(mp + "-") for mp in munged_prefixes):
            for f in _iter_claude_session_files(pdir):
                s = str(f)
                if s not in seen_paths:
                    seen_paths.add(s)
                    matched.append(f)
        else:
            fallback_dirs.append((st_dir.st_mtime_ns, ent.name, pdir))

    fallback_dirs.sort(key=lambda item: (-item[0], item[1]))
    scanned = 0
    for _mtime_ns, _name, pdir in fallback_dirs:
        if scanned >= MAX_FALLBACK_SCAN_FILES:
            break
        files = _iter_claude_session_files(pdir)
        for idx, f in enumerate(files):
            if scanned >= MAX_FALLBACK_SCAN_FILES:
                break
            scanned += 1
            first_cwd = _peek_first_cwd(f)
            if _cwd_matches_wt(first_cwd, wt_real):
                s = str(f)
                if s not in seen_paths:
                    seen_paths.add(s)
                    matched.append(f)
            elif idx == 0 and first_cwd is not None and len(files) > 20:
                # Large unrelated project bucket: skip scanning hundreds of historical sessions.
                break

    return matched


def _iter_pi_session_files(dent_path: str) -> List[pathlib.Path]:
    try:
        with os.scandir(dent_path) as fit:
            return [
                pathlib.Path(fe.path)
                for fe in sorted(fit, key=lambda e: e.name)
                if not fe.is_symlink()
                and fe.is_file(follow_symlinks=False)
                and fe.name.endswith(".jsonl")
            ]
    except OSError:
        return []


def _discover_pi_transcripts(pi_dir: pathlib.Path, wt_real: str, raw_wt: str) -> List[pathlib.Path]:
    sessions_root = pi_dir / "agent" / "sessions"
    if not _is_real_dir(pi_dir) or not _is_real_dir(pi_dir / "agent") or not _is_real_dir(sessions_root):
        return []

    pi_cores = _munge_pi_variants(wt_real, raw_wt)
    matched: List[pathlib.Path] = []
    seen_paths: Set[str] = set()
    fallback_dirs: List[Tuple[int, str]] = []
    try:
        with os.scandir(str(sessions_root)) as it:
            dirs = sorted(it, key=lambda e: e.name)
    except OSError:
        return []

    for dent in dirs:
        try:
            if dent.is_symlink() or not dent.is_dir(follow_symlinks=False):
                continue
            st_dir = dent.stat(follow_symlinks=False)
        except OSError:
            continue
        if any(dent.name == f"--{core}--" or dent.name.startswith(f"--{core}-") for core in pi_cores):
            for jf in _iter_pi_session_files(dent.path):
                s = str(jf)
                if s not in seen_paths:
                    seen_paths.add(s)
                    matched.append(jf)
        else:
            fallback_dirs.append((st_dir.st_mtime_ns, dent.path))

    fallback_dirs.sort(key=lambda item: (-item[0], item[1]))
    scanned = 0
    for _mtime_ns, dpath in fallback_dirs:
        if scanned >= MAX_FALLBACK_SCAN_FILES:
            break
        jfiles = _iter_pi_session_files(dpath)
        for idx, jf in enumerate(jfiles):
            if scanned >= MAX_FALLBACK_SCAN_FILES:
                break
            scanned += 1
            first_cwd = _peek_first_cwd(jf)
            if _cwd_matches_wt(first_cwd, wt_real):
                s = str(jf)
                if s not in seen_paths:
                    seen_paths.add(s)
                    matched.append(jf)
            elif idx == 0 and first_cwd is not None and len(jfiles) > 20:
                break

    return matched


def _discover_agy_transcripts(gemini_dir: pathlib.Path, wt_real: str) -> List[Tuple[str, pathlib.Path]]:
    """Return list of `(sid, transcript_path)` across Antigravity surfaces whose `cwds/<sid>` matches `<wt>`."""
    if not _is_real_dir(gemini_dir):
        return []

    matched_sids: List[str] = []
    seen_sids: Set[str] = set()

    for surface in _AGY_SURFACES:
        surf_dir = gemini_dir / surface
        p_data = surf_dir / "plugin_data"
        f_data = p_data / "funes"
        cwds_dir = f_data / "cwds"
        if not (
            _is_real_dir(surf_dir)
            and _is_real_dir(p_data)
            and _is_real_dir(f_data)
            and _is_real_dir(cwds_dir)
        ):
            continue
        try:
            with os.scandir(str(cwds_dir)) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for ent in entries:
            sid = ent.name
            if (
                sid in seen_sids
                or sid in (".", "..")
                or ":" in sid
                or not _AGY_SID_RE.match(sid)
            ):
                continue
            try:
                if ent.is_symlink() or not ent.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            opened = _open_regular_nofollow(pathlib.Path(ent.path), MAX_CWD_FILE_BYTES)
            if opened is None:
                continue
            raw_bytes, _ = opened
            recorded_cwd = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
            if _cwd_matches_wt(recorded_cwd, wt_real):
                seen_sids.add(sid)
                matched_sids.append(sid)

    results: List[Tuple[str, pathlib.Path]] = []
    for sid in matched_sids:
        for surface in _AGY_SURFACES:
            surf_dir = gemini_dir / surface
            brain_dir = surf_dir / "brain"
            sid_dir = brain_dir / sid
            sys_dir = sid_dir / ".system_generated"
            logs_dir = sys_dir / "logs"
            tpath = logs_dir / "transcript_full.jsonl"
            if not (
                _is_real_dir(surf_dir)
                and _is_real_dir(brain_dir)
                and _is_real_dir(sid_dir)
                and _is_real_dir(sys_dir)
                and _is_real_dir(logs_dir)
            ):
                continue
            try:
                st = os.lstat(str(tpath))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                results.append((sid, tpath))
                break

    return results


def _ensure_out_dir(out_dir: pathlib.Path) -> None:
    try:
        st = os.lstat(str(out_dir))
    except FileNotFoundError:
        out_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(str(out_dir), 0o700)
        st = os.lstat(str(out_dir))
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PreserveError(f"refusing symlink or non-directory output dir: {out_dir}")
    os.chmod(str(out_dir), 0o700)
    with os.scandir(str(out_dir)) as it:
        for ent in it:
            if ent.name.endswith(".jsonl") and not ent.name.endswith(".funes.jsonl"):
                raise PreserveError(
                    f"output dir {out_dir} contains non-funes .jsonl file {ent.name!r}"
                )


def _atomic_write_turns(dst: pathlib.Path, payload: bytes, src_stat: os.stat_result) -> bool:
    """Atomically write `.funes.jsonl` via a non-`.jsonl` temp file (`0600`), preserving mtime."""
    try:
        st_dst = os.lstat(str(dst))
        if stat.S_ISLNK(st_dst.st_mode) or not stat.S_ISREG(st_dst.st_mode):
            raise PreserveError(f"refusing symlink or non-regular output target: {dst}")
        existing = _open_regular_nofollow(dst, MAX_TRANSCRIPT_BYTES)
        if existing is not None and existing[0] == payload:
            return False
    except FileNotFoundError:
        pass

    fd, tmp_path = tempfile.mkstemp(
        dir=str(dst.parent),
        prefix=".tmp-pwt-",
        suffix=f".part.{os.getpid()}",
    )
    try:
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(payload)
            f.flush()
        os.chmod(tmp_path, 0o600)
        os.utime(tmp_path, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
        try:
            st_recheck = os.lstat(str(dst))
            if stat.S_ISLNK(st_recheck.st_mode) or not stat.S_ISREG(st_recheck.st_mode):
                raise PreserveError(f"refusing symlink or non-regular output target: {dst}")
        except FileNotFoundError:
            pass
        os.replace(tmp_path, str(dst))
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return True


def _rewrite_pending_spools(
    funes_home: pathlib.Path,
    wt_real: str,
    primary_real: str,
    warnings: List[str],
) -> int:
    caller_cwd = pathlib.Path(os.path.realpath(str(pathlib.Path.cwd())))
    try:
        _check_path_no_symlinks(caller_cwd, funes_home, "funes_home")
        fhome_abs = pathlib.Path(
            os.path.abspath(str(funes_home if funes_home.is_absolute() else (caller_cwd / funes_home)))
        )
        _check_path_no_symlinks(caller_cwd, fhome_abs, "funes_home")
    except PreserveError as exc:
        warnings.append(f"skipping spool rewrite ({exc})")
        return 0

    spool_root = fhome_abs / "spool"
    if not _is_real_dir(fhome_abs) or not _is_real_dir(spool_root):
        return 0

    rewritten = 0
    for h_id in _HARNESS_SPOOLS:
        sdir = spool_root / h_id
        if not _is_real_dir(sdir):
            continue
        try:
            with os.scandir(str(sdir)) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            warnings.append(f"cannot list spool {sdir}: {exc}")
            continue

        for ent in entries:
            if not ent.name.endswith(".funes.jsonl"):
                continue
            fpath = pathlib.Path(ent.path)
            try:
                st_link = os.lstat(str(fpath))
            except OSError:
                continue
            if stat.S_ISLNK(st_link.st_mode) or not stat.S_ISREG(st_link.st_mode):
                warnings.append(f"skipping non-regular spool entry: {fpath}")
                continue

            for attempt in range(2):
                opened = _open_regular_nofollow(fpath, MAX_TRANSCRIPT_BYTES)
                if opened is None:
                    break
                raw_bytes, src_stat = opened
                try:
                    raw_text = raw_bytes.decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    warnings.append(f"skipping invalid UTF-8 spool file: {fpath}")
                    break

                raw_lines = _split_jsonl_lines(raw_text)
                if not raw_lines:
                    break
                out_lines: List[str] = []
                changed = False
                malformed = False
                for line in raw_lines:
                    if not line.strip():
                        malformed = True
                        break
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        malformed = True
                        break
                    if not isinstance(obj, dict):
                        malformed = True
                        break
                    tcwd = obj.get("cwd")
                    if isinstance(tcwd, str) and _cwd_matches_wt(tcwd, wt_real):
                        obj["cwd"] = primary_real
                        changed = True
                    out_lines.append(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

                if malformed or not changed:
                    break

                new_payload = ("\n".join(out_lines) + "\n").encode("utf-8")
                fd = -1
                tmp_path = ""
                try:
                    fd, tmp_path = tempfile.mkstemp(
                        dir=str(sdir),
                        prefix=f".{ent.name}.",
                        suffix=f".part.{os.getpid()}",
                    )
                    with os.fdopen(fd, "wb") as f:
                        fd = -1
                        f.write(new_payload)
                        f.flush()
                    os.chmod(tmp_path, 0o600)
                    os.utime(tmp_path, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
                    try:
                        st_now = os.lstat(str(fpath))
                    except FileNotFoundError:
                        # Concurrently drained by `funes index` while `<wt>` still exists; clean up staging file.
                        os.unlink(tmp_path)
                        break
                    if stat.S_ISLNK(st_now.st_mode) or not stat.S_ISREG(st_now.st_mode):
                        os.unlink(tmp_path)
                        warnings.append(f"refusing to replace non-regular spool file: {fpath}")
                        break
                    if (st_now.st_ino, st_now.st_size, st_now.st_mtime_ns) != (
                        src_stat.st_ino,
                        src_stat.st_size,
                        src_stat.st_mtime_ns,
                    ):
                        os.unlink(tmp_path)
                        if attempt == 0:
                            continue
                        warnings.append(
                            f"spool file changed concurrently during rewrite, leaving newer copy intact: {fpath}"
                        )
                        break
                    os.replace(tmp_path, str(fpath))
                    rewritten += 1
                    break
                except OSError as exc:
                    if fd >= 0:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    if tmp_path:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                    warnings.append(f"failed rewriting spool {fpath}: {exc}")
                    break

    return rewritten


def _pure_python_is_trusted_repo(raw_repo: str, raw_funes_home: Optional[str]) -> bool:
    """Zero-subprocess pure-Python TOFU trust check (safe under poison-git test shims).

    Returns True iff `raw_repo` is a git checkout with `.git` directory whose `origin` URL
    normalizes to `owner/name`, is mapped in `$FUNES_HOME/config.toml` `[repo_remotes]`, and is
    not overridden/invalid in `<primary>/.funes.toml`.
    """
    if not raw_repo or "\x00" in raw_repo or any(ord(c) < 0x20 for c in raw_repo):
        return False
    try:
        caller_cwd = pathlib.Path(os.path.realpath(str(pathlib.Path.cwd())))
        repo_p = pathlib.Path(raw_repo)
        _check_path_no_symlinks(caller_cwd, repo_p, "--repo")
        repo_abs = pathlib.Path(os.path.abspath(str(repo_p if repo_p.is_absolute() else (caller_cwd / repo_p))))
        _check_path_no_symlinks(caller_cwd, repo_abs, "--repo")
        dot_git = repo_abs / ".git"
        st_git = os.lstat(str(dot_git))
        if stat.S_ISLNK(st_git.st_mode) or not stat.S_ISDIR(st_git.st_mode):
            return False
    except (OSError, PreserveError):
        return False

    git_cfg_opened = _open_regular_nofollow(dot_git / "config", 256 * 1024)
    if git_cfg_opened is None:
        return False
    git_cfg_text = git_cfg_opened[0].decode("utf-8", errors="replace")
    origin_url = ""
    in_origin = False
    for raw_line in git_cfg_text.splitlines():
        s = raw_line.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        if s.startswith("[") and s.endswith("]"):
            hdr = s[1:-1].strip()
            in_origin = bool(re.match(r'^remote\s+"origin"$', hdr))
            continue
        if in_origin and "=" in s:
            k, v = s.split("=", 1)
            if k.strip().lower() == "url":
                v_clean = v.strip()
                if len(v_clean) >= 2 and v_clean[0] == v_clean[-1] and v_clean[0] in ('"', "'"):
                    v_clean = v_clean[1:-1]
                origin_url = v_clean.strip()
                break
    if not origin_url or any(c.isspace() for c in origin_url) or any(c in origin_url for c in ("?", "#", "\\", "%")):
        return False

    raw_path = ""
    if "://" in origin_url:
        scheme, rest = origin_url.split("://", 1)
        if scheme.lower() == "file" or "/" not in rest:
            return False
        authority, raw_path = rest.split("/", 1)
        if not authority or authority.startswith("-"):
            return False
    elif ":" in origin_url:
        lhs, raw_path = origin_url.split(":", 1)
        if not lhs or "/" in lhs or not raw_path or raw_path.startswith("//") or ":" in raw_path:
            return False
    else:
        return False
    norm_path = raw_path.rstrip("/")
    if norm_path.endswith(".git"):
        norm_path = norm_path[:-4].rstrip("/")
    segs = [seg for seg in norm_path.split("/") if seg]
    if len(segs) < 2 or any(seg in (".", "..") or "@" in seg for seg in segs):
        return False
    owner, name = segs[-2], segs[-1]
    if not re.match(r"\A[A-Za-z0-9._-]+\Z", owner) or not re.match(r"\A[A-Za-z0-9._-]+\Z", name):
        return False
    repo_id = f"{owner}/{name}".lower()

    home = pathlib.Path.home()
    env_fhome = os.environ.get("FUNES_HOME", "").strip()
    fhome = pathlib.Path(raw_funes_home) if raw_funes_home else (pathlib.Path(env_fhome) if env_fhome else (home / ".funes"))
    fcfg_opened = _open_regular_nofollow(fhome / "config.toml", 256 * 1024)

    def _strip_comment(raw_l: str) -> str:
        in_dq = False
        in_sq = False
        esc = False
        for i_c, ch in enumerate(raw_l):
            if esc:
                esc = False
                continue
            if in_dq:
                if ch == "\\":
                    esc = True
                elif ch == '"':
                    in_dq = False
                continue
            if in_sq:
                if ch == "'":
                    in_sq = False
                continue
            if ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "#":
                return raw_l[:i_c]
        return raw_l

    def _canon_uri(u: str) -> str:
        if not isinstance(u, str) or any(ord(c) < 0x20 or ord(c) == 0x7F for c in u):
            return ""
        t = u.strip()
        if not t or any(c.isspace() for c in t) or any(c in t for c in "\\?#;|&$`'\"<>(){}*!"):
            return ""
        if t.startswith("gs://"):
            body = t[5:]
            if not body or body.startswith("/"):
                return ""
            parts = body.split("/", 1)
            bkt = parts[0]
            if not re.match(r"\A[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]\Z", bkt) or ".." in bkt:
                return ""
            if len(parts) == 2:
                psegs = [seg for seg in parts[1].split("/") if seg]
                if any(seg in (".", "..") or not re.match(r"\A[A-Za-z0-9._/@+-]+\Z", seg) for seg in psegs):
                    return ""
                pfx = "/".join(psegs)
                return f"gs://{bkt}/{pfx}" if pfx else f"gs://{bkt}"
            return f"gs://{bkt}"
        if t.startswith("hf://"):
            rest = t[5:]
            if not rest.startswith("datasets/"):
                return ""
            segs = [seg for seg in rest[9:].split("/") if seg]
            if len(segs) < 2:
                return ""
            ow, nm = segs[0], segs[1]
            if not re.match(r"\A[A-Za-z0-9._-]+\Z", ow) or ow in (".", "..") or not re.match(r"\A[A-Za-z0-9._-]+\Z", nm) or nm in (".", ".."):
                return ""
            psegs = segs[2:]
            if any(seg in (".", "..") or not re.match(r"\A[A-Za-z0-9._/@+-]+\Z", seg) for seg in psegs):
                return ""
            pfx = "/".join(psegs)
            return f"hf://datasets/{ow}/{nm}/{pfx}" if pfx else f"hf://datasets/{ow}/{nm}"
        if ":" not in t and "/" in t and not t.startswith(("/", ".", "~", "-")):
            segs = [seg for seg in t.split("/") if seg]
            if len(segs) >= 2:
                ow, nm = segs[0], segs[1]
                if re.match(r"\A[A-Za-z0-9._-]+\Z", ow) and ow not in (".", "..") and re.match(r"\A[A-Za-z0-9._-]+\Z", nm) and nm not in (".", ".."):
                    psegs = segs[2:]
                    if any(seg in (".", "..") or not re.match(r"\A[A-Za-z0-9._/@+-]+\Z", seg) for seg in psegs):
                        return ""
                    pfx = "/".join(psegs)
                    return f"hf://datasets/{ow}/{nm}/{pfx}" if pfx else f"hf://datasets/{ow}/{nm}"
        return ""

    aliases: Dict[str, str] = {}
    repo_remotes: Dict[str, str] = {}
    if fcfg_opened is not None:
        section = ""
        for raw_line in fcfg_opened[0].decode("utf-8", errors="replace").splitlines():
            s = _strip_comment(raw_line).strip()
            if not s:
                continue
            if s.startswith("[") and s.endswith("]"):
                section = s[1:-1].strip()
                continue
            if section in ("remotes", "repo_remotes") and "=" in s:
                k_part, v_part = s.split("=", 1)
                key = k_part.strip()
                if len(key) >= 2 and key[0] == key[-1] and key[0] in ('"', "'"):
                    key = key[1:-1]
                m_val = re.match(r'^\s*"([^"\\]*)"\s*$', v_part) or re.match(r"^\s*'([^']*)'\s*$", v_part)
                if not key or not m_val:
                    continue
                val = m_val.group(1).strip()
                if section == "remotes":
                    aliases[key] = val
                else:
                    repo_remotes[key.lower()] = val

    mapped_raw = repo_remotes.get(repo_id)
    local_uri = _canon_uri(aliases.get(mapped_raw, mapped_raw)) if mapped_raw else ""

    # Inspect `<repo>/.funes.toml` (`O_NOFOLLOW`):
    repo_toml = repo_abs / ".funes.toml"
    rt_exists = False
    try:
        st_rt = os.lstat(str(repo_toml))
        rt_exists = True
    except FileNotFoundError:
        st_rt = None
    except OSError:
        return False

    if not rt_exists:
        if local_uri:
            return True
        if not repo_remotes:
            bound_opened = _open_regular_nofollow(fhome / "bound", 4096)
            if bound_opened is not None:
                bspec = bound_opened[0].decode("utf-8", errors="replace").strip()
                if bspec and bspec != "local":
                    buri = _canon_uri(aliases.get(bspec, bspec))
                    if buri:
                        cand_uris = [buri]
                        if buri.startswith("hf://datasets/"):
                            cand_uris.append(buri[len("hf://datasets/") :])
                        for cu in cand_uris:
                            san = "".join(c if (c.isascii() and c.isalnum()) or c in ("-", ".") else "_" for c in cu)
                            rcpt = _open_regular_nofollow(fhome / "pushed" / (san or "default"), 16 * 1024 * 1024)
                            if rcpt is not None and rcpt[0].strip():
                                return True
        return False

    assert st_rt is not None
    if not local_uri or stat.S_ISLNK(st_rt.st_mode) or not stat.S_ISREG(st_rt.st_mode):
        return False
    rt_opened = _open_regular_nofollow(repo_toml, 64 * 1024)
    if rt_opened is None:
        return False
    rt_sec: Optional[str] = None
    rt_remote: Optional[str] = None
    for raw_line in rt_opened[0].decode("utf-8", errors="replace").splitlines():
        s = _strip_comment(raw_line).strip()
        if not s:
            continue
        if s.startswith("["):
            if s != "[memory]" or rt_sec is not None:
                return False
            rt_sec = "memory"
            continue
        if rt_sec != "memory" or "=" not in s:
            return False
        k_part, v_part = s.split("=", 1)
        if k_part.strip() != "remote" or rt_remote is not None:
            return False
        m_val = re.match(r'^\s*"([^"\\]*)"\s*$', v_part) or re.match(r"^\s*'([^']*)'\s*$", v_part)
        if not m_val:
            return False
        rt_remote = _canon_uri(aliases.get(m_val.group(1).strip(), m_val.group(1).strip()))
    if not rt_remote:
        return False
    return rt_remote == local_uri


def preserve(
    *,
    raw_repo: str,
    raw_wt: str,
    raw_out_dir: Optional[str],
    raw_funes_home: Optional[str],
    raw_claude_dir: Optional[str],
    raw_pi_dir: Optional[str],
    raw_gemini_dir: Optional[str],
    keep_live_cwd: bool = False,
) -> Dict[str, Any]:
    primary_real, wt_real, common_dir_real = _verify_linked_worktree(raw_repo, raw_wt)
    target_cwd = wt_real if keep_live_cwd else primary_real

    caller_cwd = pathlib.Path(os.path.realpath(str(pathlib.Path.cwd())))
    if raw_out_dir:
        out_p = pathlib.Path(raw_out_dir)
        _check_path_no_symlinks(caller_cwd, out_p, "--out-dir")
        out_dir = pathlib.Path(os.path.abspath(str(out_p if out_p.is_absolute() else (caller_cwd / out_p))))
        _check_path_no_symlinks(caller_cwd, out_dir, "--out-dir")
    else:
        out_p = pathlib.Path(common_dir_real) / "secondmate-funes-traces"
        _check_path_no_symlinks(pathlib.Path(common_dir_real), pathlib.Path("secondmate-funes-traces"), "traces dir")
        out_dir = out_p

    home = pathlib.Path.home()
    env_fhome = os.environ.get("FUNES_HOME", "").strip()
    funes_home = pathlib.Path(raw_funes_home) if raw_funes_home else (pathlib.Path(env_fhome) if env_fhome else (home / ".funes"))
    env_claude = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    claude_dir = pathlib.Path(raw_claude_dir) if raw_claude_dir else (pathlib.Path(env_claude) if env_claude else (home / ".claude"))
    pi_dir = pathlib.Path(raw_pi_dir) if raw_pi_dir else (home / ".pi")
    gemini_dir = pathlib.Path(raw_gemini_dir) if raw_gemini_dir else (home / ".gemini")

    warnings: List[str] = []
    staged_outputs: List[Tuple[str, bytes, os.stat_result]] = []
    by_harness: Dict[str, int] = {"claude": 0, "pi": 0, "agy": 0}

    # Best-effort worktree lease registration in `$FUNES_HOME/repo-map.json` so both live
    # (`--keep-live-cwd`) and historical spooled turns resolve `Chunk.repo` accurately.
    funes_candidates: List[pathlib.Path] = []
    sm_fbin = os.environ.get("SM_FUNES_BIN", "").strip()
    if sm_fbin and os.path.isabs(sm_fbin):
        funes_candidates.append(pathlib.Path(sm_fbin))
    else:
        sm_finst = os.environ.get("SM_FUNES_INSTALL_DIR", "").strip()
        if sm_finst and os.path.isabs(sm_finst):
            funes_candidates.append(pathlib.Path(sm_finst) / "funes")
        for seg in os.environ.get("PATH", "").split(os.pathsep):
            if seg and os.path.isabs(seg):
                funes_candidates.append(pathlib.Path(seg) / "funes")
        funes_candidates.append(home / ".local" / "bin" / "funes")
        funes_candidates.append(pathlib.Path("/opt/homebrew/bin/funes"))
        funes_candidates.append(pathlib.Path("/usr/local/bin/funes"))
    euid = os.geteuid()
    resolved_funes: Optional[str] = None
    for fc in funes_candidates:
        try:
            rf = os.path.realpath(str(fc))
            st_f = os.stat(rf)
        except OSError:
            continue
        if not stat.S_ISREG(st_f.st_mode) or not os.access(rf, os.X_OK):
            continue
        if (st_f.st_mode & 0o022) != 0 or st_f.st_uid not in (0, euid):
            continue
        if any(os.path.commonpath([rf, root_r]) == root_r for root_r in (primary_real, wt_real)):
            continue
        resolved_funes = rf
        break
    if resolved_funes:
        try:
            rec_env = _git_env()
            rec_env["FUNES_HOME"] = str(funes_home)
            subprocess.run(
                [resolved_funes, "config", "record-worktree", wt_real, "--from-checkout", primary_real],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=rec_env,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    # 1. Claude native transcripts
    for cpath in _discover_claude_transcripts(claude_dir, wt_real, raw_wt):
        opened = _open_regular_nofollow(cpath, MAX_TRANSCRIPT_BYTES)
        if opened is None:
            continue
        raw_bytes, st = opened
        recs = _parse_jsonl_objects(raw_bytes)
        res = _convert_claude_records(recs, cpath.stem, wt_real, target_cwd, _format_epoch_utc(st.st_mtime))
        if res is None:
            continue
        sid, turns = res
        payload = "".join(json.dumps(t, ensure_ascii=False, separators=(",", ":")) + "\n" for t in turns).encode("utf-8")
        staged_outputs.append((f"claude-{_safe_filename_stem(sid)}.funes.jsonl", payload, st))
        by_harness["claude"] += 1

    # 2. Pi native transcripts
    for ppath in _discover_pi_transcripts(pi_dir, wt_real, raw_wt):
        opened = _open_regular_nofollow(ppath, MAX_TRANSCRIPT_BYTES)
        if opened is None:
            continue
        raw_bytes, st = opened
        recs = _parse_jsonl_objects(raw_bytes)
        res = _convert_pi_records(recs, ppath.stem, wt_real, target_cwd, _format_epoch_utc(st.st_mtime))
        if res is None:
            continue
        sid, turns = res
        payload = "".join(json.dumps(t, ensure_ascii=False, separators=(",", ":")) + "\n" for t in turns).encode("utf-8")
        staged_outputs.append((f"pi-{_safe_filename_stem(sid)}.funes.jsonl", payload, st))
        by_harness["pi"] += 1

    # 3. Antigravity (agy) native transcripts
    for sid, apath in _discover_agy_transcripts(gemini_dir, wt_real):
        opened = _open_regular_nofollow(apath, MAX_TRANSCRIPT_BYTES)
        if opened is None:
            continue
        raw_bytes, st = opened
        recs = _parse_jsonl_objects(raw_bytes)
        turns_opt = _convert_agy_records(recs, sid, target_cwd, _format_epoch_utc(st.st_mtime))
        if turns_opt is None:
            continue
        payload = "".join(json.dumps(t, ensure_ascii=False, separators=(",", ":")) + "\n" for t in turns_opt).encode("utf-8")
        staged_outputs.append((f"agy-{_safe_filename_stem(sid)}.funes.jsonl", payload, st))
        by_harness["agy"] += 1

    written_files = 0
    if staged_outputs:
        _ensure_out_dir(out_dir)
        used_names: Dict[str, int] = {}
        for fname, payload, st in staged_outputs:
            count = used_names.get(fname, 0) + 1
            used_names[fname] = count
            if count > 1:
                stem = fname[: -len(".funes.jsonl")]
                fname = f"{stem}-{count}.funes.jsonl"
            if _atomic_write_turns(out_dir / fname, payload, st):
                written_files += 1

    # 4. Pending spool cwd rewrite (skipped under --keep-live-cwd while <wt> remains active).
    rewritten_spools = 0 if keep_live_cwd else _rewrite_pending_spools(funes_home, wt_real, primary_real, warnings)

    return {
        "enabled": True,
        "primary": primary_real,
        "worktree": wt_real,
        "out_dir": str(out_dir),
        "preserved_files": len(staged_outputs),
        "written_files": written_files,
        "by_harness": by_harness,
        "rewritten_spools": rewritten_spools,
        "warnings": warnings,
    }


def _selfcheck() -> int:
    saved_env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("SM_")}
    try:
        with tempfile.TemporaryDirectory(prefix="sm-preserve-wt-traces-") as tmp:
            root = pathlib.Path(tmp)
            primary = root / "primary"
            primary.mkdir()
            g = lambda d, *a: subprocess.run(
                ["git", "-C", str(d), "-c", "user.name=T", "-c", "user.email=t@example.com", *a],
                check=True,
                capture_output=True,
            )
            g(primary, "init", "-q", "-b", "main")
            g(primary, "remote", "add", "origin", "https://github.com/acme/demo.git")
            (primary / "a.txt").write_text("hi\n", encoding="utf-8")
            g(primary, "add", "a.txt")
            g(primary, "commit", "-qm", "init")

            wt = root / "wt-alpha"
            wt_sibling = root / "wt-alpha-2"
            g(primary, "worktree", "add", "-q", "-b", "sm/alpha", str(wt), "main")
            g(primary, "worktree", "add", "-q", "-b", "sm/alpha2", str(wt_sibling), "main")

            primary_real = os.path.realpath(str(primary))
            wt_real = os.path.realpath(str(wt))
            wt_sib_real = os.path.realpath(str(wt_sibling))

            # 1. Invalid SM_FUNES_MEMORY exits 2 BEFORE any git invocation.
            bad_bin = root / "badbin"
            bad_bin.mkdir()
            git_marker = root / "git.ran"
            git_shim = bad_bin / "git"
            git_shim.write_text(f"#!/bin/sh\ntouch '{git_marker}'\nexit 99\n", encoding="utf-8")
            git_shim.chmod(0o755)
            p_bad = subprocess.run(
                [sys.executable, "-B", __file__, "--repo", str(primary), "--worktree", str(wt)],
                env={**os.environ, "SM_FUNES_MEMORY": "bogus", "PATH": f"{bad_bin}:{os.environ.get('PATH', '')}"},
                capture_output=True,
                text=True,
            )
            assert p_bad.returncode == 2 and not git_marker.exists(), (p_bad.returncode, p_bad.stderr)

            # 2. Unset (untrusted) or 0 SM_FUNES_MEMORY exits 0 immediately without git.
            p_off = subprocess.run(
                [sys.executable, "-B", __file__, "--repo", str(primary), "--worktree", str(wt)],
                env={**os.environ, "SM_FUNES_MEMORY": "0", "PATH": f"{bad_bin}:{os.environ.get('PATH', '')}"},
                capture_output=True,
                text=True,
            )
            assert p_off.returncode == 0 and not git_marker.exists(), (p_off.returncode, p_off.stderr)

            untrusted_fhome = root / "untrusted-fhome"
            untrusted_fhome.mkdir()
            p_untrusted = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    __file__,
                    "--repo",
                    str(primary),
                    "--worktree",
                    str(wt),
                    "--funes-home",
                    str(untrusted_fhome),
                ],
                env={**os.environ, "SM_FUNES_MEMORY": "", "PATH": f"{bad_bin}:{os.environ.get('PATH', '')}"},
                capture_output=True,
                text=True,
            )
            assert p_untrusted.returncode == 0 and not git_marker.exists(), (p_untrusted.returncode, p_untrusted.stderr)

            # 3. Seed native Claude, Pi, Agy transcripts + sibling prefix trap + pending spools.
            cdir = root / "claude"
            munged = re.sub(r"[^A-Za-z0-9]", "-", wt_real)
            (cdir / "projects" / munged).mkdir(parents=True)
            (cdir / "projects" / munged / "sess-c1.jsonl").write_text(
                json.dumps({"type": "user", "cwd": f"{wt_real}/sub", "uuid": "u1", "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "fix bug"}}) + "\n"
                + json.dumps({"type": "assistant", "cwd": f"{wt_real}/sub", "uuid": "u2", "parentUuid": "u1", "timestamp": "2026-12-01T10:00:05+00:00", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_err", "name": "Edit", "input": {"file_path": "a.txt"}}]}} ) + "\n"
                + json.dumps({"type": "user", "cwd": f"{wt_real}/sub", "uuid": "u3", "parentUuid": "u2", "timestamp": "2026-12-01T10:00:06Z", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_err", "is_error": True, "content": "old_string not found"}]}}) + "\n",
                encoding="utf-8",
            )
            # Sibling worktree wt-alpha-2 must NOT be captured when tearing down wt-alpha!
            munged_sib = re.sub(r"[^A-Za-z0-9]", "-", wt_sib_real)
            (cdir / "projects" / munged_sib).mkdir(parents=True)
            (cdir / "projects" / munged_sib / "sess-sib.jsonl").write_text(
                json.dumps({"type": "user", "cwd": wt_sib_real, "uuid": "s1", "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "other"}}) + "\n",
                encoding="utf-8",
            )

            pdir = root / "pi"
            (pdir / "agent" / "sessions" / "--wt--").mkdir(parents=True)
            (pdir / "agent" / "sessions" / "--wt--" / "sess-p1.jsonl").write_text(
                json.dumps({"type": "session", "id": "ignored", "cwd": wt_real}) + "\n"
                + json.dumps({"type": "message", "id": "m1", "timestamp": "2026-12-01T10:01:00Z", "message": {"role": "user", "content": [{"type": "text", "text": "pi prompt"}]}}) + "\n"
                + json.dumps({"type": "message", "id": "m2", "parentId": "m1", "timestamp": 1796119265000, "message": {"role": "assistant", "content": [{"type": "toolCall", "id": "tc1", "name": "bash", "arguments": {"cmd": "pytest"}}]}}) + "\n"
                + json.dumps({"type": "message", "id": "m3", "parentId": "m2", "timestamp": "2026-12-01T10:01:06Z", "message": {"role": "toolResult", "toolName": "bash", "toolCallId": "tc1", "isError": True, "content": "1 failed"}}) + "\n",
                encoding="utf-8",
            )

            gdir = root / "gemini"
            cwds_dir = gdir / "antigravity-cli" / "plugin_data" / "funes" / "cwds"
            cwds_dir.mkdir(parents=True)
            (cwds_dir / "conv-agy-1").write_text(wt_real + "\n", encoding="utf-8")
            alog_dir = gdir / "antigravity" / "brain" / "conv-agy-1" / ".system_generated" / "logs"
            alog_dir.mkdir(parents=True)
            (alog_dir / "transcript_full.jsonl").write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-01T10:02:00Z", "content": "<USER_REQUEST>\nagy task\n</USER_REQUEST>\nextra"}) + "\n"
                + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T10:02:03Z", "thinking": "plan", "content": "done", "tool_calls": [{"name": "read_file", "args": {"Path": "/x"}}]}) + "\n"
                + json.dumps({"step_index": 2, "type": "GENERIC", "created_at": "2026-12-01T10:02:04Z", "error": "read failed"}) + "\n",
                encoding="utf-8",
            )

            fhome = root / "fhome"
            (fhome / "spool" / "agy").mkdir(parents=True)
            spool_file = fhome / "spool" / "agy" / "spooled-1.funes.jsonl"
            spool_file.write_text(
                json.dumps({"format": 1, "session_id": "sp1", "cwd": f"{wt_real}/nested", "turn_uuid": "t1", "seq": 0, "ts": "2026-12-01T10:03:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "hello"}], "harness": "agy"}) + "\n",
                encoding="utf-8",
            )
            fixed_mtime = 1700000000
            os.utime(str(spool_file), (fixed_mtime, fixed_mtime))

            res = preserve(
                raw_repo=str(primary),
                raw_wt=str(wt),
                raw_out_dir=None,
                raw_funes_home=str(fhome),
                raw_claude_dir=str(cdir),
                raw_pi_dir=str(pdir),
                raw_gemini_dir=str(gdir),
            )
            assert res["preserved_files"] == 3 and res["by_harness"] == {"claude": 1, "pi": 1, "agy": 1}, res
            assert res["rewritten_spools"] == 1, res

            out_dir = pathlib.Path(res["out_dir"])
            assert stat.S_IMODE(out_dir.stat().st_mode) == 0o700
            out_files = sorted(out_dir.glob("*.funes.jsonl"))
            assert len(out_files) == 3
            for of in out_files:
                assert stat.S_IMODE(of.stat().st_mode) == 0o600
                has_err_blk = False
                for line in _split_jsonl_lines(of.read_text(encoding="utf-8")):
                    t = json.loads(line)
                    _validate_turn(t)
                    assert t["cwd"] == primary_real
                    for blk in t["blocks"]:
                        if blk.get("block_type") == "tool_result" and blk.get("is_error") is True:
                            has_err_blk = True
                assert has_err_blk, f"expected is_error=True preserved in {of.name}" 

            rewritten_turn = json.loads(_split_jsonl_lines(spool_file.read_text(encoding="utf-8"))[0])
            assert rewritten_turn["cwd"] == primary_real
            assert int(spool_file.stat().st_mtime) == fixed_mtime

            # --keep-live-cwd preserves wt_real on converted turns and skips spool rewrite.
            live_out = root / "live-out"
            spool_live = fhome / "spool" / "agy" / "spooled-live.funes.jsonl"
            spool_live.write_text(
                json.dumps({"format": 1, "session_id": "splive", "cwd": f"{wt_real}/nested", "turn_uuid": "t1", "seq": 0, "ts": "2026-12-01T10:03:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "live"}], "harness": "agy"}) + "\n",
                encoding="utf-8",
            )
            res_live = preserve(
                raw_repo=str(primary),
                raw_wt=str(wt),
                raw_out_dir=str(live_out),
                raw_funes_home=str(fhome),
                raw_claude_dir=str(cdir),
                raw_pi_dir=str(pdir),
                raw_gemini_dir=str(gdir),
                keep_live_cwd=True,
            )
            assert res_live["rewritten_spools"] == 0, res_live
            for of in sorted(live_out.glob("*.funes.jsonl")):
                for line in _split_jsonl_lines(of.read_text(encoding="utf-8")):
                    assert json.loads(line)["cwd"] == wt_real
            assert json.loads(_split_jsonl_lines(spool_live.read_text(encoding="utf-8"))[0])["cwd"] == f"{wt_real}/nested"

            # Auto-enabled when SM_FUNES_MEMORY="" and repo is trusted in config.toml [repo_remotes].
            (fhome / "config.toml").write_text('[repo_remotes]\n"acme/demo" = "gs://team-bucket/demo"\n', encoding="utf-8")
            auto_out = root / "auto-out"
            p_auto = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    __file__,
                    "--repo",
                    str(primary),
                    "--worktree",
                    str(wt),
                    "--out-dir",
                    str(auto_out),
                    "--funes-home",
                    str(fhome),
                    "--claude-dir",
                    str(cdir),
                    "--pi-dir",
                    str(pdir),
                    "--gemini-dir",
                    str(gdir),
                    "--keep-live-cwd",
                    "--json",
                ],
                env={**os.environ, "SM_FUNES_MEMORY": ""},
                capture_output=True,
                text=True,
            )
            assert p_auto.returncode == 0, p_auto.stderr
            auto_summary = json.loads(p_auto.stdout)
            assert auto_summary["enabled"] is True and auto_summary["preserved_files"] == 3, auto_summary

            # Primary checkout refused as --worktree.
            try:
                preserve(
                    raw_repo=str(primary),
                    raw_wt=str(primary),
                    raw_out_dir=None,
                    raw_funes_home=str(fhome),
                    raw_claude_dir=str(cdir),
                    raw_pi_dir=str(pdir),
                    raw_gemini_dir=str(gdir),
                )
                raise AssertionError("primary checkout accepted as --worktree")
            except PreserveError:
                pass

        print("preserve-worktree-traces selfcheck OK")
        return 0
    finally:
        for k, v in saved_env.items():
            os.environ[k] = v


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("selfcheck", "--selfcheck"):
        return _selfcheck()

    env_mode = os.environ.get("SM_FUNES_MEMORY", "")
    if env_mode not in ("", "0", "1"):
        sys.stderr.write(f"preserve-worktree-traces: invalid SM_FUNES_MEMORY={env_mode!r}; want 0 or 1\n")
        return 2

    ap = argparse.ArgumentParser(description="Preserve worktree coding-agent traces before worktree removal.")
    ap.add_argument("--repo", required=True, help="Primary repository checkout path")
    ap.add_argument("--worktree", required=True, help="Linked worktree path about to be removed")
    ap.add_argument("--out-dir", default=None, help="Override output directory (default: <git-common-dir>/secondmate-funes-traces)")
    ap.add_argument("--funes-home", default=None, help="Override FUNES_HOME directory (default: $FUNES_HOME or ~/.funes)")
    ap.add_argument("--claude-dir", default=None, help="Override Claude config dir (default: $CLAUDE_CONFIG_DIR or ~/.claude)")
    ap.add_argument("--pi-dir", default=None, help="Override Pi dir (default: ~/.pi)")
    ap.add_argument("--gemini-dir", default=None, help="Override Gemini/Antigravity dir (default: ~/.gemini)")
    ap.add_argument("--keep-live-cwd", action="store_true", help="Keep live worktree cwd instead of rewriting to primary")
    ap.add_argument("--force", action="store_true", help="Run even when SM_FUNES_MEMORY is unset/0")
    ap.add_argument("--json", action="store_true", help="Print JSON summary on stdout")
    args = ap.parse_args(argv)

    enabled = args.force or env_mode == "1" or (
        env_mode == "" and _pure_python_is_trusted_repo(args.repo, args.funes_home)
    )
    if not enabled:
        if args.json:
            print(json.dumps({"enabled": False, "preserved_files": 0, "rewritten_spools": 0, "warnings": []}, sort_keys=True))
        return 0

    try:
        summary = preserve(
            raw_repo=args.repo,
            raw_wt=args.worktree,
            raw_out_dir=args.out_dir,
            raw_funes_home=args.funes_home,
            raw_claude_dir=args.claude_dir,
            raw_pi_dir=args.pi_dir,
            raw_gemini_dir=args.gemini_dir,
            keep_live_cwd=args.keep_live_cwd,
        )
    except PreserveError as exc:
        sys.stderr.write(f"preserve-worktree-traces: {exc}\n")
        return 1

    for w in summary["warnings"]:
        sys.stderr.write(f"preserve-worktree-traces: warning: {w}\n")

    if args.json:
        print(json.dumps(summary, sort_keys=True))
    else:
        print(
            f"preserve-worktree-traces: preserved {summary['preserved_files']} transcript(s) "
            f"({summary['written_files']} written), rewrote {summary['rewritten_spools']} spool file(s) -> {summary['out_dir']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
