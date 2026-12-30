#!/usr/bin/env python3
"""audit-to-funes.py -- convert Secondmate versioned audit/ artifacts to funes format-1 JSONL.

  audit-to-funes.py [--repo DIR] [--audit-dir DIR] [--out DIR]
                    [--source git|worktree] [--ref REF]
                    [--cwd PATH] [--require-repo] [--json]
  audit-to-funes.py selfcheck | --selfcheck

Converts Secondmate's four versioned per-artifact audit surfaces:
  - audit/decision/<YYYY-MM-DD>--<slug>.md
  - audit/flow/<YYYY-MM-DD>--<slug>.md
  - audit/reviews/<JIRA-KEY>--<task>.json
  - audit/events/<kind>/<event_id>.json

Legacy aggregate ledgers (decisions.jsonl, audit/metrics.jsonl, audit/lens-coverage.jsonl,
audit/merge-ledger.jsonl) are never modified or disrupted and are excluded by default.

Design invariants:
  - Emits strict funes format-1 .funes.jsonl (no unknown fields; zero Lance schema divergence).
  - Non-'user' semantic roles ('decision', 'flow', 'review', 'event') prevent funes's
    is_scaffolding() rule from hiding Markdown '##' headings in sessions/recall/sketch.
  - Deterministic, colon-free, content-addressed IDs: identical content produces identical
    session_id/turn_uuid/ts across every teammate's clone (zero duplicates in shared GCS),
    while amended files emit a fresh turn_uuid so edits are indexed append-only.
  - Event timestamps derive strictly from the UTC prefix of event_id (YYYYMMDDTHHMMSSZ-),
    avoiding naive-local-time and missing-timestamp drift across the 6 team event kinds.
  - Fail-closed on symlinks, FIFOs, corrupt files, invalid calendar dates, and size caps.
  - Writes atomically via non-.jsonl temp files (0600) into a gitignored directory
    (default: <repo>/.secondmate/funes-audit), never touching tracked audit/ or funes spool.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # never litter bin/__pycache__ (breaks verify-tools-integrity.sh)

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import unicodedata
from typing import Any, Dict, List, Optional, Sequence, Tuple

HARNESS = "secondmate-audit"
FORMAT_VERSION = 1
MAX_FILE_BYTES = 256 * 1024
MAX_FILES = 2000
MAX_TOTAL_BYTES = 32 * 1024 * 1024

_MD_HEADER_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2}) [—-] (.*)$")
_MD_FILE_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})--")
_EVENT_ID_TS_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z-")
_KIND_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,31}\Z")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_REPO_SEG_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_URL_SCHEME_RE = re.compile(r"\A[A-Za-z][A-Za-z0-9+.-]*\Z")
_PORT_SUFFIX_RE = re.compile(r":\d+\Z")
_ALLOWED_GIT_MODES = {"100644", "100755"}


class ConvertError(Exception):
    """Fail-closed conversion refusal."""


def _validate_funes_memory_env() -> None:
    v = os.environ.get("SM_FUNES_MEMORY")
    if v not in (None, "", "0", "1"):
        raise ConvertError(f"invalid SM_FUNES_MEMORY={v!r}: must be unset, 0, or 1")


def _load_sibling(filename: str, mod_name: str):
    path = pathlib.Path(__file__).resolve().with_name(filename)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ConvertError(f"cannot load sibling module {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sanitize_id(raw: str, max_len: int = 80) -> str:
    cleaned = _SAFE_ID_RE.sub("_", raw).strip("._-")
    if not cleaned:
        cleaned = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    if len(cleaned) > max_len:
        suffix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
        cleaned = f"{cleaned[: max_len - 11]}-{suffix}"
    assert ":" not in cleaned
    return cleaned


def _git_env() -> Dict[str, str]:
    env = os.environ.copy()
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"):
        env.pop(k, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(repo: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        env=_git_env(),
    )


def _normalize_remote_identity(url: str) -> Optional[str]:
    """Match funes/src/traces/repo.rs::identity -> strict owner/name, rejecting URL spoofing."""
    if not isinstance(url, str):
        return None
    if any(unicodedata.category(c).startswith("C") for c in url):
        return None
    u = url.strip()
    if not u or any(c.isspace() for c in u):
        return None
    if any(c in u for c in ("?", "#", "\\", "%")):
        return None
    if "://" in u:
        scheme, rest = u.split("://", 1)
        if not _URL_SCHEME_RE.match(scheme) or scheme.lower() == "file":
            return None
        if "/" not in rest:
            return None
        authority, raw_path = rest.split("/", 1)
        if not authority or authority.count("@") > 1:
            return None
        if "@" in authority:
            userinfo, hostport = authority.split("@", 1)
            if not userinfo or not hostport:
                return None
        else:
            hostport = authority
        host = _PORT_SUFFIX_RE.sub("", hostport)
        if not host or host.startswith(("-", ":")) or (":" in host and not (host.startswith("[") and host.endswith("]"))):
            return None
    elif ":" in u:
        lhs, raw_path = u.split(":", 1)
        if not lhs or "/" in lhs or lhs.count("@") > 1:
            return None
        if not raw_path or raw_path.startswith("//") or ":" in raw_path:
            return None
        if "@" in lhs:
            userinfo, host = lhs.split("@", 1)
            if not userinfo or not host:
                return None
        else:
            host = lhs
        if not host or host.startswith("-"):
            return None
    else:
        return None
    path = raw_path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4].rstrip("/")
    segs = [s for s in path.split("/") if s]
    if len(segs) < 2 or any(s in (".", "..") or "@" in s for s in segs):
        return None
    owner, name = segs[-2], segs[-1]
    if not _REPO_SEG_RE.match(owner) or not _REPO_SEG_RE.match(name) or owner in (".", "..") or name in (".", ".."):
        return None
    return f"{owner}/{name}"


def _resolve_git_context_with_ident(repo_dir: pathlib.Path) -> Tuple[Optional[pathlib.Path], str, str]:
    """Return (primary_checkout_root, lowercased_repo_id, original_case_repo_ident).

    Prefers the primary checkout root derived from --git-common-dir so emitted `cwd`
    remains a valid directory even after a linked worktree is torn down.
    """
    top = _git(repo_dir, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return None, "local", ""
    toplevel = pathlib.Path(top.stdout.decode("utf-8", errors="strict").strip())
    primary = toplevel
    common = _git(repo_dir, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode == 0:
        cpath = pathlib.Path(common.stdout.decode("utf-8", errors="strict").strip())
        if cpath.name == ".git" and cpath.parent.is_dir():
            primary = cpath.parent

    # Match funes/src/traces/repo.rs::origin_of_cwd: if `origin` exists, it is authoritative
    # (never fall back to `remote -v` when `origin` has an invalid/spoofed URL).
    origin = _git(repo_dir, "remote", "get-url", "origin")
    if origin.returncode == 0:
        ident = _normalize_remote_identity(origin.stdout.decode("utf-8", errors="replace").strip())
        return (primary, ident.lower(), ident) if ident else (primary, "local", "")

    rem = _git(repo_dir, "remote", "-v")
    by_lower: Dict[str, str] = {}
    if rem.returncode == 0:
        for line in rem.stdout.decode("utf-8", errors="replace").split("\n"):
            line = line.rstrip("\r")
            if "\t" not in line:
                continue
            _rname, rest = line.split("\t", 1)
            for suffix in (" (fetch)", " (push)"):
                if rest.endswith(suffix):
                    rest = rest[: -len(suffix)]
                    break
            ident = _normalize_remote_identity(rest)
            if ident:
                by_lower.setdefault(ident.lower(), ident)
    if len(by_lower) == 1:
        only_lower, only_ident = next(iter(by_lower.items()))
        return primary, only_lower, only_ident
    return primary, "local", ""


def _resolve_git_context(repo_dir: pathlib.Path) -> Tuple[Optional[pathlib.Path], str]:
    primary, repo_id, _ = _resolve_git_context_with_ident(repo_dir)
    return primary, repo_id


def _git_author_map(repo_dir: pathlib.Path, ref: str, audit_rel: str) -> Dict[str, str]:
    """Collect last-touch git author ('Name <email>') per file under audit_rel in one git call."""
    r = _git(
        repo_dir,
        "log",
        "--format=SMCOMMIT\t%an <%ae>",
        "--name-only",
        ref,
        "--",
        audit_rel,
    )
    if r.returncode != 0:
        return {}
    authors: Dict[str, str] = {}
    cur_author = ""
    for line in r.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("SMCOMMIT\t"):
            cur_author = line[len("SMCOMMIT\t") :].strip()
        elif line and cur_author and line not in authors:
            authors[line] = cur_author
    return authors


def _parse_date_utc(date_str: str, path_label: str) -> str:
    try:
        d = dt.date.fromisoformat(date_str)
    except ValueError as exc:
        raise ConvertError(f"{path_label}: invalid calendar date {date_str!r}") from exc
    return f"{d.isoformat()}T00:00:00Z"


def _parse_rfc3339_utc(ts_str: str, path_label: str) -> str:
    if not isinstance(ts_str, str) or not ts_str.strip():
        raise ConvertError(f"{path_label}: missing timestamp")
    raw = ts_str.strip()
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = dt.datetime.fromisoformat(norm)
    except ValueError as exc:
        raise ConvertError(f"{path_label}: invalid ISO-8601 timestamp {ts_str!r}") from exc
    if parsed.tzinfo is None:
        raise ConvertError(f"{path_label}: naive timestamp without timezone offset {ts_str!r}")
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_event_id_utc(event_id: str, path_label: str) -> str:
    m = _EVENT_ID_TS_RE.match(event_id)
    if not m:
        raise ConvertError(f"{path_label}: event_id {event_id!r} missing UTC YYYYMMDDTHHMMSSZ- prefix")
    y, mo, d, hh, mm, ss = (int(g) for g in m.groups())
    try:
        stamp = dt.datetime(y, mo, d, hh, mm, ss, tzinfo=dt.timezone.utc)
    except ValueError as exc:
        raise ConvertError(f"{path_label}: invalid UTC timestamp in event_id {event_id!r}") from exc
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_regular_no_symlinks(root: pathlib.Path, rel_parts: Sequence[str]) -> pathlib.Path:
    cur = root
    for idx, part in enumerate(rel_parts):
        cur = cur / part
        try:
            st = os.lstat(str(cur))
        except OSError as exc:
            raise ConvertError(f"cannot inspect {cur}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ConvertError(f"refusing symlink in audit tree: {cur}")
        if idx < len(rel_parts) - 1:
            if not stat.S_ISDIR(st.st_mode):
                raise ConvertError(f"refusing non-directory ancestor: {cur}")
        else:
            if not stat.S_ISREG(st.st_mode):
                raise ConvertError(f"refusing non-regular file (FIFO/device/dir): {cur}")
    return cur


def _read_regular_file_bounded(path: pathlib.Path, label: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise ConvertError(f"{label}: cannot open regular file safely: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConvertError(f"{label}: not a regular file")
        if st.st_size > MAX_FILE_BYTES:
            raise ConvertError(f"{label}: exceeds {MAX_FILE_BYTES} byte cap ({st.st_size} bytes)")
        chunks: List[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if total > MAX_FILE_BYTES:
                raise ConvertError(f"{label}: exceeds {MAX_FILE_BYTES} byte cap while reading")
            chunks.append(buf)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _discover_from_git(
    repo_dir: pathlib.Path, ref: str, audit_rel: str
) -> List[Tuple[str, str, bytes, Optional[str]]]:
    """Return sorted list of (category, rel_path, raw_bytes, git_author).

    category in {'decision', 'flow', 'review', 'event:<kind>'}.
    Reads only regular git blobs (100644/100755); fails closed on symlinks (120000) or gitlinks (160000).
    """
    rev = _git(repo_dir, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if rev.returncode != 0:
        raise ConvertError(f"git ref {ref!r} does not resolve to a commit in {repo_dir}")

    prefix = audit_rel.strip("/")
    ls = _git(repo_dir, "ls-tree", "-r", "-z", ref, "--", prefix)
    if ls.returncode != 0:
        raise ConvertError(f"git ls-tree failed for {ref}:{prefix}: {ls.stderr.decode('utf-8', errors='replace').strip()}")

    authors = _git_author_map(repo_dir, ref, prefix)
    entries: List[Tuple[str, str, str, Optional[str]]] = []  # (category, rel_path, blob_sha, author)

    for raw_entry in ls.stdout.split(b"\0"):
        if not raw_entry:
            continue
        try:
            meta, path_bytes = raw_entry.split(b"\t", 1)
            mode, obj_type, blob_sha = meta.decode("ascii").split(" ")
            rel_path = path_bytes.decode("utf-8", errors="strict")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ConvertError(f"malformed git ls-tree entry under {prefix}: {exc}") from exc

        sub = rel_path[len(prefix) + 1 :] if rel_path.startswith(prefix + "/") else rel_path
        parts = sub.split("/") if sub else []

        # Fail closed on ANY committed symlink (120000) or submodule/gitlink (160000) at audit,
        # audit/{decision,flow,reviews,events}, audit/events/<kind>, or beneath them.
        relevant_dir_or_file = (
            rel_path == prefix
            or (len(parts) >= 1 and parts[0] in ("decision", "flow", "reviews", "events"))
        )
        if relevant_dir_or_file and (mode not in _ALLOWED_GIT_MODES or obj_type != "blob"):
            raise ConvertError(f"{rel_path}: refusing non-regular git object (mode={mode}, type={obj_type})")

        category: Optional[str] = None
        if len(parts) == 2 and parts[0] in ("decision", "flow") and parts[1].endswith(".md"):
            category = parts[0]
        elif len(parts) == 2 and parts[0] == "reviews" and parts[1].endswith(".json"):
            category = "review"
        elif len(parts) == 3 and parts[0] == "events" and parts[2].endswith(".json"):
            if not _KIND_RE.match(parts[1]):
                raise ConvertError(f"{rel_path}: invalid event kind directory {parts[1]!r}")
            category = f"event:{parts[1]}"
        else:
            continue

        entries.append((category, rel_path, blob_sha, authors.get(rel_path)))

    entries.sort(key=lambda e: e[1])
    if len(entries) > MAX_FILES:
        raise ConvertError(f"audit tree has {len(entries)} files, exceeding MAX_FILES={MAX_FILES}")
    if not entries:
        return []

    stdin_payload = "".join(f"{blob_sha}\n" for _, _, blob_sha, _ in entries).encode("ascii")
    chk = subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "cat-file",
            "--batch-check=%(objectname) %(objecttype) %(objectsize)",
        ],
        input=stdin_payload,
        capture_output=True,
        env=_git_env(),
    )
    if chk.returncode != 0:
        raise ConvertError(f"git cat-file --batch-check failed: {chk.stderr.decode('utf-8', errors='replace').strip()}")
    chk_lines = [ln for ln in chk.stdout.decode("ascii", errors="replace").splitlines() if ln.strip()]
    if len(chk_lines) != len(entries):
        raise ConvertError(f"git cat-file --batch-check returned {len(chk_lines)} lines for {len(entries)} entries")
    expected_sizes: List[int] = []
    for (_, rel_path, blob_sha, _), line in zip(entries, chk_lines):
        parts = line.split()
        if len(parts) != 3 or parts[1] != "blob":
            raise ConvertError(f"{rel_path}: git cat-file -s failed for {blob_sha}")
        nbytes = int(parts[2])
        if nbytes > MAX_FILE_BYTES:
            raise ConvertError(f"{rel_path}: exceeds {MAX_FILE_BYTES} byte cap ({nbytes} bytes)")
        expected_sizes.append(nbytes)

    batch = subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "cat-file",
            "--batch",
        ],
        input=stdin_payload,
        capture_output=True,
        env=_git_env(),
    )
    if batch.returncode != 0:
        raise ConvertError(f"git cat-file --batch failed: {batch.stderr.decode('utf-8', errors='replace').strip()}")

    out: List[Tuple[str, str, bytes, Optional[str]]] = []
    raw_stream = batch.stdout
    pos = 0
    for (category, rel_path, blob_sha, author), expected_len in zip(entries, expected_sizes):
        nl = raw_stream.find(b"\n", pos)
        if nl < 0:
            raise ConvertError(f"{rel_path}: git cat-file blob failed for {blob_sha}")
        hdr = raw_stream[pos:nl].decode("ascii", errors="replace").split()
        if len(hdr) != 3 or hdr[1] != "blob" or int(hdr[2]) != expected_len:
            raise ConvertError(f"{rel_path}: git cat-file blob failed for {blob_sha}")
        start = nl + 1
        end = start + expected_len
        if end + 1 > len(raw_stream) or raw_stream[end : end + 1] != b"\n":
            raise ConvertError(f"{rel_path}: truncated git cat-file --batch stream for {blob_sha}")
        out.append((category, rel_path, raw_stream[start:end], author))
        pos = end + 1
    return out


def _discover_from_worktree(
    audit_dir: pathlib.Path, audit_rel: str
) -> List[Tuple[str, str, bytes, Optional[str]]]:
    """Read audit/{decision,flow,reviews,events} directly from disk with strict lstat/O_NOFOLLOW checks."""
    try:
        st_root = os.lstat(str(audit_dir))
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ConvertError(f"cannot inspect {audit_dir}: {exc}") from exc
    if stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode):
        raise ConvertError(f"refusing symlink or non-directory audit root: {audit_dir}")

    prefix = audit_rel.strip("/")
    items: List[Tuple[str, str, bytes, Optional[str]]] = []

    def _scan_dir(sub_parts: Sequence[str], suffix: str, category: str) -> None:
        cur = audit_dir
        for part in sub_parts:
            cur = cur / part
            try:
                st = os.lstat(str(cur))
            except FileNotFoundError:
                return
            except OSError as exc:
                raise ConvertError(f"cannot inspect {cur}: {exc}") from exc
            if stat.S_ISLNK(st.st_mode):
                raise ConvertError(f"refusing symlink directory: {cur}")
            if not stat.S_ISDIR(st.st_mode):
                raise ConvertError(f"refusing non-directory: {cur}")
        try:
            with os.scandir(str(cur)) as it:
                names = sorted(e.name for e in it if e.name.endswith(suffix))
        except OSError as exc:
            raise ConvertError(f"cannot list {cur}: {exc}") from exc
        for name in names:
            rel_parts = list(sub_parts) + [name]
            full = _check_regular_no_symlinks(audit_dir, rel_parts)
            rel_label = "/".join([prefix, *rel_parts])
            data = _read_regular_file_bounded(full, rel_label)
            items.append((category, rel_label, data, None))

    _scan_dir(("decision",), ".md", "decision")
    _scan_dir(("flow",), ".md", "flow")
    _scan_dir(("reviews",), ".json", "review")

    events_root = audit_dir / "events"
    try:
        st_ev = os.lstat(str(events_root))
    except FileNotFoundError:
        st_ev = None
    except OSError as exc:
        raise ConvertError(f"cannot inspect {events_root}: {exc}") from exc
    if st_ev is not None:
        if stat.S_ISLNK(st_ev.st_mode) or not stat.S_ISDIR(st_ev.st_mode):
            raise ConvertError(f"refusing symlink or non-directory: {events_root}")
        try:
            with os.scandir(str(events_root)) as it:
                kind_names = sorted(e.name for e in it if not e.name.startswith("."))
        except OSError as exc:
            raise ConvertError(f"cannot list {events_root}: {exc}") from exc
        for kind in kind_names:
            if not _KIND_RE.match(kind):
                raise ConvertError(f"{events_root / kind}: invalid event kind directory {kind!r}")
            _scan_dir(("events", kind), ".json", f"event:{kind}")

    if len(items) > MAX_FILES:
        raise ConvertError(f"audit tree has {len(items)} files, exceeding MAX_FILES={MAX_FILES}")
    items.sort(key=lambda x: x[1])
    return items


def _make_turn(
    *,
    session_id: str,
    turn_uuid: str,
    seq: int,
    ts: str,
    role: str,
    text: str,
    cwd: Optional[str],
    parent_uuid: Optional[str] = None,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    turn: Dict[str, Any] = {
        "format": FORMAT_VERSION,
        "session_id": session_id,
        "turn_uuid": turn_uuid,
        "seq": seq,
        "ts": ts,
        "role": role,
        "harness": HARNESS,
        "blocks": [{"block_type": "text", "text": text}],
    }
    if cwd:
        turn["cwd"] = cwd
    if parent_uuid:
        turn["parent_uuid"] = parent_uuid
    if model and isinstance(model, str) and model.strip():
        turn["model"] = model.strip()
    return turn


def _convert_markdown(
    kind: str,
    rel_path: str,
    raw: bytes,
    repo_hash: str,
    cwd: Optional[str],
    author: Optional[str],
) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        body = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ConvertError(f"{rel_path}: invalid UTF-8: {exc}") from exc
    if not body.strip():
        raise ConvertError(f"{rel_path}: empty markdown audit file")

    stem = pathlib.PurePosixPath(rel_path).stem
    first_line = body.splitlines()[0].strip()
    m = _MD_HEADER_RE.match(first_line)
    if m:
        date_str, title = m.group(1), m.group(2).strip()
    else:
        mf = _MD_FILE_DATE_RE.match(stem)
        if not mf:
            raise ConvertError(f"{rel_path}: missing '## YYYY-MM-DD — Title' header and YYYY-MM-DD-- filename prefix")
        date_str = mf.group(1)
        title = first_line.lstrip("#").strip() or stem

    ts = _parse_date_utc(date_str, rel_path)
    safe_stem = _sanitize_id(stem)
    chash = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    session_id = f"sm-audit-{repo_hash}-{kind}-{safe_stem}"
    turn_uuid = f"{safe_stem}@{chash}"

    header_lines = [
        f"Secondmate {kind}: {title}",
        f"Path: {rel_path}",
        f"Date: {date_str}",
    ]
    if author:
        header_lines.append(f"Author: {author}")
    rendered = "\n".join(header_lines) + "\n\n" + body.strip()

    turn = _make_turn(
        session_id=session_id,
        turn_uuid=turn_uuid,
        seq=0,
        ts=ts,
        role=kind,
        text=rendered,
        cwd=cwd,
    )
    return session_id, [turn]


def _convert_review(
    rel_path: str,
    raw: bytes,
    repo_hash: str,
    cwd: Optional[str],
    author: Optional[str],
    review_mod,
) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        text = raw.decode("utf-8", errors="strict")
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConvertError(f"{rel_path}: invalid JSON: {exc}") from exc

    errors = review_mod.validate(data)
    if errors:
        raise ConvertError(f"{rel_path}: invalid review attestation: {'; '.join(errors)}")

    ts = _parse_rfc3339_utc(data["reviewed_at"], rel_path)
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    chash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    stem = pathlib.PurePosixPath(rel_path).stem
    safe_stem = _sanitize_id(stem)
    session_id = f"sm-audit-{repo_hash}-review-{safe_stem}"
    checker = data["checker"]
    model = checker.get("model")

    summary_lines = [
        f"Secondmate review attestation: {data['jira_key']} / {data['task_id']}",
        f"Path: {rel_path}",
        f"Verdict: {data['verdict']}",
        f"Base SHA: {data['base_sha']}",
        f"Checked SHA: {data['checked_sha']}",
        f"Checker: {checker['harness']} / {checker['provider']} / {checker['model']}",
        f"Reviewed at: {ts}",
    ]
    if author:
        summary_lines.append(f"Author: {author}")
    if data.get("tests"):
        summary_lines.append("Tests: " + "; ".join(data["tests"]))
    audit_links = data.get("audit") if isinstance(data.get("audit"), dict) else {}
    flow_ref = audit_links.get("flow") or data.get("flow_path")
    decision_ref = audit_links.get("decision") or data.get("decision_path")
    if isinstance(flow_ref, str) and flow_ref.strip():
        summary_lines.append(f"Flow: {flow_ref.strip()}")
    if isinstance(decision_ref, str) and decision_ref.strip():
        summary_lines.append(f"Decision: {decision_ref.strip()}")

    summary_uuid = f"{safe_stem}-summary@{chash}"
    turns: List[Dict[str, Any]] = [
        _make_turn(
            session_id=session_id,
            turn_uuid=summary_uuid,
            seq=0,
            ts=ts,
            role="review",
            text="\n".join(summary_lines),
            cwd=cwd,
            model=model,
        )
    ]

    for idx, rnd in enumerate(data["review_rounds"], 1):
        rnum = rnd["number"]
        r_lines = [
            f"Secondmate review round {rnum}: {data['jira_key']} / {data['task_id']}",
            f"Verdict: {rnd['verdict']}",
        ]
        lc = rnd.get("lens_coverage")
        if isinstance(lc, dict) and lc:
            r_lines.append("Lenses: " + ", ".join(sorted(lc.keys())))
        diag = rnd.get("diagnostic")
        if isinstance(diag, str) and diag.strip():
            r_lines.append(f"Diagnostic: {diag.strip()}")
        findings = rnd.get("findings") or []
        if findings:
            r_lines.append("Findings:")
            for f in findings:
                r_lines.append(f"- {f}")
        else:
            r_lines.append("Findings: none")

        turns.append(
            _make_turn(
                session_id=session_id,
                turn_uuid=f"{safe_stem}-r{rnum}@{chash}",
                seq=idx,
                ts=ts,
                role="review",
                text="\n".join(r_lines),
                cwd=cwd,
                parent_uuid=summary_uuid,
                model=model,
            )
        )
    return session_id, turns


def _convert_event(
    kind: str,
    rel_path: str,
    raw: bytes,
    repo_hash: str,
    cwd: Optional[str],
    author: Optional[str],
) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        text = raw.decode("utf-8", errors="strict")
        rec = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConvertError(f"{rel_path}: invalid JSON event: {exc}") from exc

    stem = pathlib.PurePosixPath(rel_path).stem
    if not isinstance(rec, dict) or not isinstance(rec.get("event_id"), str):
        raise ConvertError(f"{rel_path}: event must be a JSON object with string event_id")
    if rec["event_id"] != stem:
        raise ConvertError(f"{rel_path}: event_id {rec['event_id']!r} does not match filename stem {stem!r}")
    if rec.get("event_kind") != kind:
        raise ConvertError(f"{rel_path}: event_kind {rec.get('event_kind')!r} does not match directory {kind!r}")

    ts = _parse_event_id_utc(rec["event_id"], rel_path)
    canonical = json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    chash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    safe_stem = _sanitize_id(stem)
    session_id = f"sm-audit-{repo_hash}-event-{kind}-{safe_stem}"
    turn_uuid = f"{safe_stem}@{chash}"

    lines = [
        f"Secondmate team event ({kind}): {rec['event_id']}",
        f"Path: {rel_path}",
        f"Timestamp: {ts}",
    ]
    for key in (
        "task",
        "task_id",
        "ev",
        "verdict",
        "lesson_id",
        "outcome",
        "title",
        "q",
        "a",
        "reason",
        "evidence",
        "action",
        "target",
        "previous_owner",
        "active_owner",
        "status",
        "inherited_sha",
    ):
        val = rec.get(key)
        if isinstance(val, str) and val.strip():
            lines.append(f"{key}: {val.strip()}")
    if author:
        lines.append(f"Author: {author}")
    lines.append("")
    lines.append(json.dumps(rec, sort_keys=True, indent=2, ensure_ascii=False))

    turn = _make_turn(
        session_id=session_id,
        turn_uuid=turn_uuid,
        seq=0,
        ts=ts,
        role="event",
        text="\n".join(lines),
        cwd=cwd,
    )
    return session_id, [turn]


def _check_path_no_symlinks(base: pathlib.Path, raw_target: pathlib.Path, label: str) -> None:
    """Walk every existing component along `raw_target` with os.lstat, refusing any symlink
    or non-directory ancestor (including relative `../symlink/child`, `nonexistent/../symlink/child`,
    absolute `/.../symlink/child`, and symlinked `<repo>/.secondmate`), while tolerating macOS
    OS root aliases (`/var -> private/var`, `/tmp -> private/tmp`, `/etc -> private/etc`).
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
            # Do NOT return early: a subsequent `..` segment (e.g. `nonexistent/../symlink/child`)
            # collapses back to an existing directory under os.path.abspath().
            continue
        except OSError as exc:
            raise ConvertError(f"cannot inspect {label} component {cur}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            if (
                sys.platform == "darwin"
                and str(cur) in ("/var", "/tmp", "/etc")
                and os.readlink(str(cur)) == f"private/{cur.name}"
            ):
                continue
            raise ConvertError(f"refusing symlink in {label} path: {cur}")
        if not stat.S_ISDIR(st.st_mode):
            raise ConvertError(f"refusing non-directory in {label} path: {cur}")


def _atomic_write_if_changed(path: pathlib.Path, data: bytes) -> bool:
    """Write data atomically (0600, temp file NOT ending in .jsonl). Return True if written."""
    try:
        st = os.lstat(str(path))
        if stat.S_ISLNK(st.st_mode):
            raise ConvertError(f"refusing to overwrite symlink output path: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise ConvertError(f"refusing non-regular output path: {path}")
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ConvertError(f"cannot inspect output file {path}: {exc}") from exc

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".part")
    except OSError as exc:
        raise ConvertError(f"cannot stage output file {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
        os.chmod(tmp, 0o600)
        os.replace(tmp, str(path))
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ConvertError(f"cannot write output file {path}: {exc}") from exc
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def convert(
    *,
    repo_dir: pathlib.Path,
    audit_dir: Optional[pathlib.Path],
    out_dir: Optional[pathlib.Path],
    source: str,
    ref: str,
    explicit_cwd: Optional[str],
    require_repo: bool,
) -> Dict[str, Any]:
    _validate_funes_memory_env()
    repo_dir = repo_dir.resolve()
    primary_root, repo_id, repo_ident = _resolve_git_context_with_ident(repo_dir)

    if explicit_cwd is not None:
        cwd_path = pathlib.Path(explicit_cwd)
        if not cwd_path.is_dir():
            raise ConvertError(f"--cwd does not exist or is not a directory: {explicit_cwd}")
        cwd_val: Optional[str] = str(cwd_path.resolve())
    else:
        cwd_val = str(primary_root) if primary_root is not None else None

    if require_repo and (primary_root is None or repo_id == "local"):
        raise ConvertError(f"--require-repo set, but {repo_dir} has no resolvable git remote")

    # Keep raw_audit / raw_out un-resolved so _check_path_no_symlinks walks every component
    # including relative `../symlink/child`, `nonexistent/../symlink/child`, and `<repo>/.secondmate`,
    # AND also validate the final os.path.abspath() target so validator and consumer inspect the exact same path.
    caller_cwd = pathlib.Path(os.path.realpath(str(pathlib.Path.cwd())))
    if audit_dir is None:
        env_audit = os.environ.get("SM_AUDIT_DIR")
        raw_audit = pathlib.Path(env_audit) if env_audit else pathlib.Path("audit")
        audit_base = repo_dir
        audit_dir = pathlib.Path(os.path.abspath(str(raw_audit if raw_audit.is_absolute() else (repo_dir / raw_audit))))
    else:
        raw_audit = audit_dir
        audit_base = caller_cwd
        audit_dir = pathlib.Path(os.path.abspath(str(raw_audit if raw_audit.is_absolute() else (caller_cwd / raw_audit))))

    if out_dir is None:
        out_base = primary_root if primary_root is not None else repo_dir
        raw_out = pathlib.Path(".secondmate") / "funes-audit"
        out_dir = pathlib.Path(os.path.abspath(str(out_base / raw_out)))
    else:
        raw_out = out_dir
        out_base = caller_cwd
        out_dir = pathlib.Path(os.path.abspath(str(raw_out if raw_out.is_absolute() else (caller_cwd / raw_out))))

    _check_path_no_symlinks(out_base, raw_out, "output dir")
    _check_path_no_symlinks(out_base, out_dir, "output dir")
    if source == "worktree":
        _check_path_no_symlinks(audit_base, raw_audit, "audit dir")
        _check_path_no_symlinks(audit_base, audit_dir, "audit dir")

    # Refuse writing inside the audit directory itself (would mix with tracked files or legacy .jsonl).
    try:
        out_dir.relative_to(audit_dir)
        raise ConvertError(f"refusing to write .funes.jsonl inside audit dir {audit_dir}")
    except ValueError:
        pass
    try:
        out_dir.resolve().relative_to(audit_dir.resolve())
        raise ConvertError(f"refusing to write .funes.jsonl inside audit dir {audit_dir}")
    except ValueError:
        pass

    try:
        audit_rel = audit_dir.relative_to(repo_dir).as_posix()
    except ValueError:
        try:
            audit_rel = audit_dir.resolve().relative_to(repo_dir).as_posix()
        except ValueError:
            audit_rel = "audit"
            if source == "git":
                raise ConvertError(f"--source git requires --audit-dir inside --repo ({repo_dir})")

    if source == "git":
        discovered = _discover_from_git(repo_dir, ref, audit_rel)
    elif source == "worktree":
        # Reuse team-events mode check only if SM_TEAM_MODE is set to catch typos consistently.
        te_mod = _load_sibling("team-events.py", "sm_team_events")
        try:
            te_mod.team_mode()
        except te_mod.TeamEventError as exc:
            raise ConvertError(str(exc)) from exc
        discovered = _discover_from_worktree(audit_dir, audit_rel)
    else:
        raise ConvertError(f"invalid --source {source!r}: expected 'git' or 'worktree'")

    review_mod = _load_sibling("review-attestation.py", "sm_review_attestation")
    repo_hash = hashlib.sha256(repo_id.encode("utf-8")).hexdigest()[:12]

    # Phase 1: parse, validate, and serialize EVERYTHING in memory before touching out_dir (fail closed).
    planned: List[Tuple[str, bytes, int]] = []  # (filename, payload_bytes, turn_count)
    seen_files: Dict[str, str] = {}
    total_bytes = 0
    counts: Dict[str, int] = {"decision": 0, "flow": 0, "review": 0, "event": 0}

    for category, rel_path, raw, author in discovered:
        if category in ("decision", "flow"):
            sid, turns = _convert_markdown(category, rel_path, raw, repo_hash, cwd_val, author)
            counts[category] += 1
        elif category == "review":
            sid, turns = _convert_review(rel_path, raw, repo_hash, cwd_val, author, review_mod)
            counts["review"] += 1
        elif category.startswith("event:"):
            kind = category.split(":", 1)[1]
            sid, turns = _convert_event(kind, rel_path, raw, repo_hash, cwd_val, author)
            counts["event"] += 1
        else:
            raise ConvertError(f"internal: unexpected category {category!r}")

        fname = f"{sid}.funes.jsonl"
        if fname in seen_files:
            raise ConvertError(f"session filename collision between {seen_files[fname]} and {rel_path}: {fname}")
        seen_files[fname] = rel_path

        payload = "".join(
            json.dumps(t, ensure_ascii=False, separators=(",", ":")) + "\n" for t in turns
        ).encode("utf-8")
        total_bytes += len(payload)
        if total_bytes > MAX_TOTAL_BYTES:
            raise ConvertError(f"total output exceeds MAX_TOTAL_BYTES={MAX_TOTAL_BYTES}")
        planned.append((fname, payload, len(turns)))

    # Phase 2: validate out_dir is not a symlink and contains no foreign .jsonl files.
    try:
        st_out = os.lstat(str(out_dir))
    except FileNotFoundError:
        st_out = None
    except OSError as exc:
        raise ConvertError(f"cannot inspect output dir {out_dir}: {exc}") from exc
    if st_out is not None:
        if stat.S_ISLNK(st_out.st_mode) or not stat.S_ISDIR(st_out.st_mode):
            raise ConvertError(f"refusing symlink or non-directory output dir: {out_dir}")
        with os.scandir(str(out_dir)) as it:
            for ent in it:
                if ent.name.endswith(".jsonl") and not ent.name.endswith(".funes.jsonl"):
                    raise ConvertError(
                        f"output dir {out_dir} contains non-funes .jsonl file {ent.name!r} "
                        "(funes index rejects mixed .jsonl directories)"
                    )

    written = 0
    unchanged = 0
    total_turns = 0
    for fname, payload, nturns in planned:
        total_turns += nturns
        if _atomic_write_if_changed(out_dir / fname, payload):
            written += 1
        else:
            unchanged += 1

    return {
        "out_dir": str(out_dir),
        "source": source,
        "repo_id": repo_id,
        "repo_ident": repo_ident,
        "cwd": cwd_val,
        "files": len(planned),
        "turns": total_turns,
        "written": written,
        "unchanged": unchanged,
        "counts": counts,
    }


def _selfcheck() -> int:
    """Hermetic selfcheck (isolated from ambient SM_* env vars and host timezone)."""
    saved_env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("SM_")}
    try:
        with tempfile.TemporaryDirectory(prefix="sm-audit-to-funes-") as tmp:
            root = pathlib.Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            g = lambda *a: subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=Alice", "-c", "user.email=alice@example.com", *a],
                check=True,
                capture_output=True,
            )
            g("init", "-q")
            g("remote", "add", "origin", "https://github.com/acme/demo.git")

            (repo / "audit" / "decision").mkdir(parents=True)
            (repo / "audit" / "flow").mkdir(parents=True)
            (repo / "audit" / "reviews").mkdir(parents=True)
            for kind in ("hold", "metrics", "merge", "lens-coverage", "lesson-proposal", "lesson-feedback", "handover"):
                (repo / "audit" / "events" / kind).mkdir(parents=True)

            (repo / "audit" / "decision" / "2026-10-01--pick-gcs.md").write_text(
                "## 2026-10-01 — Pick GCS backend\n\n- **Decisions:** Use gs:// per repo.\n",
                encoding="utf-8",
            )
            (repo / "audit" / "flow" / "2026-10-01--pick-gcs.md").write_text(
                "## 2026-10-01 — Pick GCS backend\n\n- **Rounds:** 2\n",
                encoding="utf-8",
            )
            (repo / "audit" / "reviews" / "PROJ-1--pick-gcs.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "task_id": "pick-gcs",
                        "jira_key": "PROJ-1",
                        "base_sha": "a" * 40,
                        "checked_sha": "b" * 40,
                        "checker": {"harness": "agy", "provider": "google", "model": "gemini-4-hydrogen-high"},
                        "review_rounds": [
                            {"number": 1, "verdict": "fail", "findings": ["src/a.rs:10 bug"], "lens_coverage": {"qa/coverage": True}},
                            {"number": 2, "verdict": "pass", "findings": [], "lens_coverage": {"qa/coverage": True}},
                        ],
                        "verdict": "pass",
                        "tests": ["cargo test"],
                        "reviewed_at": "2026-10-01T12:30:00Z",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            sample_events = {
                "hold": {"event_id": "20261001T120000Z-mac-11111111111111111111111111111111", "event_kind": "hold", "ev": "hold", "ts": "2026-10-01T17:30:00", "task": "pick-gcs", "q": "ship?"},
                "metrics": {"event_id": "20261001T120500Z-mac-22222222222222222222222222222222", "event_kind": "metrics", "ts": "2026-10-01T17:35:00", "task": "pick-gcs", "verdict": "pass"},
                "merge": {"event_id": "20261001T121000Z-mac-33333333333333333333333333333333", "event_kind": "merge", "ts": "2026-10-01T17:40:00", "task": "pick-gcs"},
                "lens-coverage": {"event_id": "20261001T121500Z-mac-44444444444444444444444444444444", "event_kind": "lens-coverage", "timestamp": 1790856900.5, "lenses": ["qa/coverage"]},
                "lesson-proposal": {"event_id": "20261001T122000Z-mac-55555555555555555555555555555555", "event_kind": "lesson-proposal", "task_id": "pick-gcs", "title": "Always filter push"},
                "lesson-feedback": {"event_id": "20261001T122500Z-mac-66666666666666666666666666666666", "event_kind": "lesson-feedback", "lesson_id": "x", "outcome": "helpful"},
                "handover": {
                    "event_id": "20261001T123000Z-mac-77777777777777777777777777777777--pick-gcs",
                    "event_kind": "handover",
                    "action": "activated",
                    "target": "pick-gcs",
                    "previous_owner": "alice@example.com",
                    "active_owner": "bob@example.com",
                    "status": "active",
                    "inherited_sha": "b" * 40,
                    "reason": "shift handover",
                },
            }
            for kind, rec in sample_events.items():
                (repo / "audit" / "events" / kind / f"{rec['event_id']}.json").write_text(
                    json.dumps(rec) + "\n", encoding="utf-8"
                )
            g("add", "audit")
            g("commit", "-qm", "seed audit")

            out1 = root / "out1"
            res1 = convert(
                repo_dir=repo,
                audit_dir=None,
                out_dir=out1,
                source="git",
                ref="HEAD",
                explicit_cwd=None,
                require_repo=True,
            )
            assert res1["files"] == 10 and res1["turns"] == 12 and res1["written"] == 10, res1

            # Idempotency check: second run rewrites 0 files.
            res2 = convert(
                repo_dir=repo,
                audit_dir=None,
                out_dir=out1,
                source="git",
                ref="HEAD",
                explicit_cwd=None,
                require_repo=True,
            )
            assert res2["written"] == 0 and res2["unchanged"] == 10, res2

            ho_turn = json.loads(next(out1.glob("*handover*.funes.jsonl")).read_text(encoding="utf-8").splitlines()[0])
            ho_text = ho_turn["blocks"][0]["text"]
            for expected_hdr in (
                "action: activated",
                "target: pick-gcs",
                "previous_owner: alice@example.com",
                "active_owner: bob@example.com",
                "status: active",
                f"inherited_sha: {'b' * 40}",
            ):
                assert expected_hdr in ho_text, (expected_hdr, ho_text)

            # Verify no turn uses role='user' (avoids is_scaffolding on '##') and all ts end in 'Z'.
            for p in sorted(out1.glob("*.funes.jsonl")):
                for line in p.read_text(encoding="utf-8").splitlines():
                    t = json.loads(line)
                    assert t["format"] == 1 and t["harness"] == HARNESS
                    assert t["role"] != "user"
                    assert t["ts"].endswith("Z")
                    assert ":" not in t["session_id"] and ":" not in t["turn_uuid"]

            # Edit produces fresh turn_uuid (append-only edit visibility).
            dec_file = repo / "audit" / "decision" / "2026-10-01--pick-gcs.md"
            old_turn = json.loads(next(out1.glob("*decision*.funes.jsonl")).read_text(encoding="utf-8").splitlines()[0])
            dec_file.write_text("## 2026-10-01 — Pick GCS backend\n\n- **Decisions:** Amended decision.\n", encoding="utf-8")
            out_wt = root / "out_wt"
            convert(repo_dir=repo, audit_dir=None, out_dir=out_wt, source="worktree", ref="HEAD", explicit_cwd=None, require_repo=False)
            new_turn = json.loads(next(out_wt.glob("*decision*.funes.jsonl")).read_text(encoding="utf-8").splitlines()[0])
            assert new_turn["session_id"] == old_turn["session_id"] and new_turn["turn_uuid"] != old_turn["turn_uuid"]

            # Symlink must fail closed in worktree mode (and leave output untouched).
            bad_out = root / "bad_out"
            os.symlink("/etc/hosts", str(repo / "audit" / "decision" / "2026-10-02--link.md"))
            try:
                convert(repo_dir=repo, audit_dir=None, out_dir=bad_out, source="worktree", ref="HEAD", explicit_cwd=None, require_repo=False)
                raise AssertionError("symlink was accepted")
            except ConvertError:
                pass
            assert not bad_out.exists()

            # Symlink committed to git must fail closed in git mode.
            g("add", "audit/decision/2026-10-02--link.md")
            g("commit", "-qm", "bad symlink")
            try:
                convert(repo_dir=repo, audit_dir=None, out_dir=bad_out, source="git", ref="HEAD", explicit_cwd=None, require_repo=False)
                raise AssertionError("git symlink was accepted")
            except ConvertError:
                pass
            assert not bad_out.exists()

        print("audit-to-funes selfcheck OK")
        return 0
    finally:
        for k, v in saved_env.items():
            os.environ[k] = v


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("selfcheck", "--selfcheck"):
        return _selfcheck()

    ap = argparse.ArgumentParser(description="Convert Secondmate audit/ artifacts to funes format-1 JSONL.")
    ap.add_argument("--repo", default=".", help="Repository checkout directory (default: .)")
    ap.add_argument("--audit-dir", default=None, help="Audit directory (default: $SM_AUDIT_DIR or <repo>/audit)")
    ap.add_argument("--out", default=None, help="Output directory for .funes.jsonl files (default: <repo>/.secondmate/funes-audit)")
    ap.add_argument("--source", choices=("git", "worktree"), default="git", help="Read reviewed git blobs (default) or live worktree")
    ap.add_argument("--ref", default="HEAD", help="Git ref when --source=git (default: HEAD)")
    ap.add_argument("--cwd", default=None, help="Override emitted turn cwd (must be an existing directory)")
    ap.add_argument("--require-repo", action="store_true", help="Fail closed if git repo/remote cannot be resolved")
    ap.add_argument("--json", action="store_true", help="Print JSON summary on stdout")
    args = ap.parse_args(argv)

    try:
        summary = convert(
            repo_dir=pathlib.Path(args.repo),
            audit_dir=pathlib.Path(args.audit_dir) if args.audit_dir else None,
            out_dir=pathlib.Path(args.out) if args.out else None,
            source=args.source,
            ref=args.ref,
            explicit_cwd=args.cwd,
            require_repo=args.require_repo,
        )
    except ConvertError as exc:
        sys.stderr.write(f"audit-to-funes: {exc}\n")
        return 1

    if args.json:
        print(json.dumps(summary, sort_keys=True))
    else:
        print(
            f"audit-to-funes: {summary['files']} file(s), {summary['turns']} turn(s) "
            f"({summary['written']} written, {summary['unchanged']} unchanged) -> {summary['out_dir']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
