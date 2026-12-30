#!/usr/bin/env python3
"""auto-sync-memory.py -- non-blocking background coordinator for Secondmate + Funes memory sync.

  auto-sync-memory.py --hook <claude-session-start|claude-stop|agy>
  auto-sync-memory.py --trigger <hold|close-out|handover> [--repo DIR] [--flush-now]
  auto-sync-memory.py --worker --repo DIR
  auto-sync-memory.py --status [--repo DIR] [--json]
  auto-sync-memory.py selfcheck | --selfcheck

Layer 0 (synchronous hook/trigger path, <20ms, zero subprocesses on skip):
  - Pure-Python `os.lstat` git/worktree discovery (safe under poison-git test shims).
  - Tri-state `SM_FUNES_MEMORY`: `1` = explicit on, `0` = hard off, unset/empty = auto-enabled
    iff the checkout's `origin` (`owner/name`) is explicitly trusted in `$FUNES_HOME/config.toml`
    `[repo_remotes]` (and `<primary>/.funes.toml` is not `UNTRUSTED`, `OVERRIDDEN`, or `INVALID`),
    plus a strictly gated host-bound fallback (`--repo <owner/name>`) when `[repo_remotes]` is empty.
  - Pure-Python local diff check across `$FUNES_HOME/spool/{claude,pi,agy}`, preserved worktree
    traces vs `$FUNES_HOME/state.json` `file_sig`, live worktree transcripts, primary `audit/`
    watermark, and local Lance `_versions` vs push receipt + 30-minute `.verified` TTL.
  - Leak-free detachment (`stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL, close_fds=True,
    start_new_session=True`) so hooks return in <25ms without blocking tool turns or leaking pipes.

Layer 1 (single-flight `--worker` under `$FUNES_HOME/auto-sync/locks/<repo-slug>.lock`):
  - Two-tier coalescing (`20s` quiet / `120s` max batch on turn hooks; `0s` on `--flush-now`).
  - Monotonic `dirty_gen` / `synced_gen` trailing-edge loop so concurrent turns during an upload
    never drop newly indexed chunks.
  - Harvests live worktrees (`preserve-worktree-traces.py --keep-live-cwd`), converts `audit/`,
    indexes locally, and runs bounded `funes push --current-repo --if-ahead --probe-timeout-ms 2500`
    (falling back gracefully on older `funes` 1.17.0..1.19.0).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import fcntl
import json
import os
import pathlib
import re
import stat
import time
import unicodedata

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

MAX_STDIN_BYTES = 512 * 1024
MAX_CFG_BYTES = 256 * 1024
MAX_STATE_JSON_BYTES = 8 * 1024 * 1024
MAX_LOG_BYTES = 128 * 1024  # 2 files * 128 KiB = <256 KiB total per repo
VERIFIED_TTL_SECS = 1800
DEFAULT_QUIET_SECS = 20.0
DEFAULT_MAX_BATCH_SECS = 120.0
DEFAULT_PUSH_TIMEOUT_SECS = 120
DEFAULT_PROBE_TIMEOUT_MS = 2500

_URL_SCHEME_RE = re.compile(r"\A[A-Za-z][A-Za-z0-9+.-]*\Z")
_PORT_SUFFIX_RE = re.compile(r":\d+\Z")
_REPO_SEG_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_BUCKET_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]\Z")
_PREFIX_CHAR_RE = re.compile(r"\A[A-Za-z0-9._/@+-]+\Z")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HARNESS_SPOOLS = ("claude", "pi", "agy")
_AGY_SURFACES = ("antigravity-cli", "antigravity", "antigravity-ide")
_TOKEN_SCRUB_PATTERNS: Optional[Tuple[Tuple[re.Pattern[str], str], ...]] = None


def _get_token_scrub_patterns() -> Tuple[Tuple[re.Pattern[str], str], ...]:
    global _TOKEN_SCRUB_PATTERNS
    if _TOKEN_SCRUB_PATTERNS is None:
        _TOKEN_SCRUB_PATTERNS = (
            (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1[REDACTED]"),
            (re.compile(r"\bhf_[A-Za-z0-9]{12,}\b"), "hf_[REDACTED]"),
            (re.compile(r"\bya29\.[A-Za-z0-9._\-]{12,}\b"), "ya29.[REDACTED]"),
            (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b"), "gh_[REDACTED]"),
            (re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), "AIza[REDACTED]"),
        )
    return _TOKEN_SCRUB_PATTERNS


def _utc_now_iso() -> str:
    import datetime as dt

    now = dt.datetime.now(dt.timezone.utc)
    return f"{now.year:04d}-{now.month:02d}-{now.day:02d}T{now.hour:02d}:{now.minute:02d}:{now.second:02d}Z"


def _funes_home() -> pathlib.Path:
    raw = os.environ.get("FUNES_HOME", "").strip()
    if raw:
        return pathlib.Path(raw)
    return pathlib.Path.home() / ".funes"


def _repo_slug(repo_id: str) -> str:
    if "/" in repo_id:
        owner, name = repo_id.split("/", 1)
        clean = f"{_SAFE_SLUG_RE.sub('_', owner)}__{_SAFE_SLUG_RE.sub('_', name)}"
    else:
        clean = _SAFE_SLUG_RE.sub("_", repo_id)
    clean = clean.strip("._-")
    if not clean or len(clean) > 120:
        import hashlib

        digest = hashlib.sha256(repo_id.encode("utf-8", errors="replace")).hexdigest()[:16]
        clean = f"{clean[:96]}-{digest}" if clean else digest
    return clean


def _receipt_rel_path(uri: str) -> pathlib.Path:
    """Match `funes/src/memory/receipt.rs::sanitize` byte-for-byte."""
    sanitized = "".join(
        c if (c.isascii() and c.isalnum()) or c in ("-", ".") else "_"
        for c in uri.strip()
    )
    return pathlib.Path(sanitized or "default")


def _receipt_rel_candidates(uri: str) -> List[pathlib.Path]:
    """Return candidate receipt filenames matching `funes` (`hub::format_hf` + `receipt::sanitize`).

    Canonicalized root HF URIs look like `hf://datasets/<owner>/<name>`, whereas `funes`
    formats unprefixed HF remotes as `<owner>/<name>` -> `$FUNES_HOME/pushed/<owner>_<name>`.
    """
    primary = _receipt_rel_path(uri)
    out = [primary]
    if uri.startswith("hf://datasets/"):
        alt = _receipt_rel_path(uri[len("hf://datasets/") :])
        if alt not in out:
            out.append(alt)
    return out


def _strip_toml_comment(raw: str) -> str:
    in_dq = False
    in_sq = False
    esc = False
    for idx, ch in enumerate(raw):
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
            return raw[:idx]
    return raw


def _unquote_toml_str(raw: str) -> Optional[str]:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        if "\\" not in inner:
            return inner
        try:
            return bytes(inner, "utf-8").decode("unicode_escape")
        except Exception:
            return None
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    return None


def _validate_remote_prefix(raw_prefix: str) -> Optional[str]:
    segs = [seg for seg in raw_prefix.split("/") if seg]
    for seg in segs:
        if seg in (".", "..") or not _PREFIX_CHAR_RE.match(seg):
            return None
    return "/".join(segs)


def _canon_remote_uri(raw: str) -> str:
    """Strictly validate and canonicalize a remote URI matching `init-repo-funes.sh::canonicalize_remote`."""
    if not isinstance(raw, str) or any(unicodedata.category(c).startswith("C") for c in raw):
        return ""
    s = raw.strip()
    if not s or any(c.isspace() for c in s):
        return ""
    if any(c in s for c in "\\?#;|&$`'\"<>(){}*!"):
        return ""
    if s.startswith("gs://"):
        rest = s[5:]
        if not rest or rest.startswith("/"):
            return ""
        parts = rest.split("/", 1)
        bucket = parts[0]
        if not _BUCKET_RE.match(bucket) or ".." in bucket:
            return ""
        if len(parts) == 2:
            prefix = _validate_remote_prefix(parts[1])
            if prefix is None:
                return ""
        else:
            prefix = ""
        return f"gs://{bucket}/{prefix}" if prefix else f"gs://{bucket}"
    if s.startswith("hf://"):
        rest = s[5:]
        if not rest.startswith("datasets/"):
            return ""
        segs = [seg for seg in rest[len("datasets/") :].split("/") if seg]
        if len(segs) < 2:
            return ""
        owner, name = segs[0], segs[1]
        if not _REPO_SEG_RE.match(owner) or owner in (".", "..") or not _REPO_SEG_RE.match(name) or name in (".", ".."):
            return ""
        prefix_opt = _validate_remote_prefix("/".join(segs[2:])) if len(segs) > 2 else ""
        if prefix_opt is None:
            return ""
        return f"hf://datasets/{owner}/{name}/{prefix_opt}" if prefix_opt else f"hf://datasets/{owner}/{name}"
    if ":" not in s and "/" in s and not s.startswith(("/", ".", "~", "-")):
        segs = [seg for seg in s.split("/") if seg]
        if len(segs) >= 2:
            owner, name = segs[0], segs[1]
            if _REPO_SEG_RE.match(owner) and owner not in (".", "..") and _REPO_SEG_RE.match(name) and name not in (".", ".."):
                prefix_opt = _validate_remote_prefix("/".join(segs[2:])) if len(segs) > 2 else ""
                if prefix_opt is None:
                    return ""
                return f"hf://datasets/{owner}/{name}/{prefix_opt}" if prefix_opt else f"hf://datasets/{owner}/{name}"
    return ""


def _normalize_remote_identity(url: str) -> Optional[str]:
    """Match `funes/src/traces/repo.rs::identity` -> strict `owner/name`."""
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
        hostport = authority.split("@", 1)[1] if "@" in authority else authority
        if "@" in authority and not authority.split("@", 1)[0]:
            return None
        host = _PORT_SUFFIX_RE.sub("", hostport)
        if not host or host.startswith(("-", ":")) or (
            ":" in host and not (host.startswith("[") and host.endswith("]"))
        ):
            return None
    elif ":" in u:
        lhs, raw_path = u.split(":", 1)
        if not lhs or "/" in lhs or lhs.count("@") > 1:
            return None
        if not raw_path or raw_path.startswith("//") or ":" in raw_path:
            return None
        host = lhs.split("@", 1)[1] if "@" in lhs else lhs
        if "@" in lhs and not lhs.split("@", 1)[0]:
            return None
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


def _open_regular_nofollow(path: pathlib.Path, max_bytes: int) -> Optional[Tuple[bytes, os.stat_result]]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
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


def _is_real_dir(path: pathlib.Path) -> bool:
    try:
        st = os.lstat(str(path))
        return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
    except OSError:
        return False


def _ensure_private_dir(path: pathlib.Path) -> bool:
    """Ensure `path` and its auto-sync subdirs are real non-symlink `0700` directories."""
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        try:
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(str(path), 0o700)
            st = os.lstat(str(path))
        except OSError:
            return False
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    try:
        os.chmod(str(path), 0o700)
    except OSError:
        pass
    return True


def _atomic_write_json_nofollow(path: pathlib.Path, data: Dict[str, Any]) -> bool:
    if not _ensure_private_dir(path.parent):
        return False
    try:
        st_dst = os.lstat(str(path))
        if stat.S_ISLNK(st_dst.st_mode) or not stat.S_ISREG(st_dst.st_mode):
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return False

    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    import tempfile

    fd = -1
    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=f".tmp.{os.getpid()}")
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
        os.chmod(tmp_path, 0o600)
        try:
            st_recheck = os.lstat(str(path))
            if stat.S_ISLNK(st_recheck.st_mode) or not stat.S_ISREG(st_recheck.st_mode):
                os.unlink(tmp_path)
                return False
        except FileNotFoundError:
            pass
        os.replace(tmp_path, str(path))
        return True
    except OSError:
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
        return False


def _read_json_nofollow(path: pathlib.Path, max_bytes: int = MAX_CFG_BYTES) -> Dict[str, Any]:
    opened = _open_regular_nofollow(path, max_bytes)
    if opened is None:
        return {}
    try:
        val = json.loads(opened[0].decode("utf-8", errors="replace"))
        return val if isinstance(val, dict) else {}
    except json.JSONDecodeError:
        return {}


def _scrub_secrets_from_log(text: str) -> str:
    out = text
    for pat, repl in _get_token_scrub_patterns():
        out = pat.sub(repl, out)
    return out


def _append_rotated_log(log_path: pathlib.Path, message: str) -> None:
    if not _ensure_private_dir(log_path.parent):
        return
    clean_msg = _scrub_secrets_from_log(message.rstrip("\r\n"))
    line = f"[{_utc_now_iso()}] {clean_msg}\n".encode("utf-8", errors="replace")
    try:
        st = os.lstat(str(log_path))
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return
        if st.st_size + len(line) > MAX_LOG_BYTES:
            bak = log_path.with_name(log_path.name + ".1")
            try:
                st_b = os.lstat(str(bak))
                if stat.S_ISLNK(st_b.st_mode):
                    return
            except FileNotFoundError:
                pass
            os.replace(str(log_path), str(bak))
    except FileNotFoundError:
        pass
    except OSError:
        return

    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_APPEND
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(str(log_path), flags, 0o600)
    except OSError:
        return
    try:
        st_f = os.fstat(fd)
        if not stat.S_ISREG(st_f.st_mode):
            return
        os.chmod(str(log_path), 0o600)
        os.write(fd, line)
    except OSError:
        pass
    finally:
        os.close(fd)


def _open_lock_fd_nofollow(lock_path: pathlib.Path, nonblocking: bool = True) -> Optional[int]:
    if not _ensure_private_dir(lock_path.parent):
        return None
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        op = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        fcntl.flock(fd, op)
        return fd
    except OSError:
        os.close(fd)
        return None


def _pure_python_discover_git(start_dir: str) -> Optional[Tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path]]:
    """Pure-Python `os.lstat` walk locating `(checkout_root, primary_root, git_dir, common_dir)`.

    Spawns ZERO subprocesses so non-git directories under poison-git test shims exit untouched.
    """
    if not start_dir or "\x00" in start_dir:
        return None
    try:
        cur = pathlib.Path(os.path.realpath(start_dir))
    except OSError:
        return None

    while True:
        dot_git = cur / ".git"
        try:
            st = os.lstat(str(dot_git))
        except FileNotFoundError:
            parent = cur.parent
            if parent == cur:
                return None
            cur = parent
            continue
        except OSError:
            return None

        if stat.S_ISLNK(st.st_mode):
            return None
        if stat.S_ISDIR(st.st_mode):
            return cur, cur, dot_git, dot_git
        if stat.S_ISREG(st.st_mode):
            opened = _open_regular_nofollow(dot_git, 4096)
            if opened is None:
                return None
            line = opened[0].decode("utf-8", errors="replace").strip()
            if not line.startswith("gitdir:"):
                return None
            raw_gd = line[len("gitdir:") :].strip()
            gd_path = pathlib.Path(raw_gd)
            if not gd_path.is_absolute():
                gd_path = cur / gd_path
            try:
                git_dir = pathlib.Path(os.path.realpath(str(gd_path)))
            except OSError:
                return None
            if not _is_real_dir(git_dir):
                return None
            cdir_file = _open_regular_nofollow(git_dir / "commondir", 4096)
            if cdir_file is not None:
                rel_cd = cdir_file[0].decode("utf-8", errors="replace").strip()
                cd_p = pathlib.Path(rel_cd)
                if not cd_p.is_absolute():
                    cd_p = git_dir / cd_p
                try:
                    common_dir = pathlib.Path(os.path.realpath(str(cd_p)))
                except OSError:
                    return None
            else:
                common_dir = git_dir
            if not _is_real_dir(common_dir):
                return None
            primary_root = common_dir.parent if common_dir.name == ".git" else cur
            return cur, primary_root, git_dir, common_dir
        return None


def _parse_git_config_origin_and_email(common_dir: pathlib.Path) -> Tuple[str, str, str]:
    """Return `(repo_ident, repo_id_lower, git_user_email)` from `<common_dir>/config` in pure Python."""
    opened = _open_regular_nofollow(common_dir / "config", MAX_CFG_BYTES)
    if opened is None:
        return "", "", ""
    text = opened[0].decode("utf-8", errors="replace")
    section = ""
    remote_name = ""
    remotes: Dict[str, str] = {}
    email = ""

    for raw_line in text.splitlines():
        s = raw_line.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        if s.startswith("[") and s.endswith("]"):
            hdr = s[1:-1].strip()
            m_rem = re.match(r'^remote\s+"([^"]+)"$', hdr)
            if m_rem:
                section = "remote"
                remote_name = m_rem.group(1)
            else:
                section = hdr.lower()
                remote_name = ""
            continue
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        key = k.strip().lower()
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if section == "remote" and key == "url" and remote_name and remote_name not in remotes:
            remotes[remote_name] = val.strip()
        elif section == "user" and key == "email" and not email:
            email = val.strip()

    if "origin" in remotes:
        ident = _normalize_remote_identity(remotes["origin"])
        return (ident, ident.lower(), email) if ident else ("", "", email)

    by_lower: Dict[str, str] = {}
    for url in remotes.values():
        ident = _normalize_remote_identity(url)
        if ident:
            by_lower.setdefault(ident.lower(), ident)
    if len(by_lower) == 1:
        only_lower, only_ident = next(iter(by_lower.items()))
        return only_ident, only_lower, email
    return "", "", email


def _parse_funes_local_config(fhome: pathlib.Path) -> Dict[str, Any]:
    """Parse `$FUNES_HOME/config.toml` (`[remotes]`, `[repo_remotes]`, `[identity]`, `[gcs]`) safely."""
    out: Dict[str, Any] = {
        "exists": False,
        "valid": True,
        "remotes": {},
        "repo_remotes": {},
        "author": "",
        "gcs_sa": "",
        "gcs_endpoint": "",
        "gcs_skip_sig": False,
    }
    cfg_path = fhome / "config.toml"
    try:
        st = os.lstat(str(cfg_path))
    except FileNotFoundError:
        return out
    except OSError:
        out["valid"] = False
        return out
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        out["valid"] = False
        return out

    opened = _open_regular_nofollow(cfg_path, MAX_CFG_BYTES)
    if opened is None:
        out["valid"] = False
        return out
    out["exists"] = True
    section = ""
    for raw_line in opened[0].decode("utf-8", errors="replace").splitlines():
        s = _strip_toml_comment(raw_line).strip()
        if not s:
            continue
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1].strip()
            continue
        if "=" not in s:
            continue
        k_part, v_part = s.split("=", 1)
        key_unq = _unquote_toml_str(k_part)
        key = key_unq if key_unq is not None else k_part.strip()
        v_clean = v_part.strip()
        str_val = _unquote_toml_str(v_clean)
        if str_val is not None:
            str_val = str_val.strip()
        if section == "remotes" and key and str_val is not None:
            out["remotes"][key] = str_val
        elif section == "repo_remotes" and key and str_val is not None:
            out["repo_remotes"][key.lower()] = str_val
        elif section == "identity" and key == "author" and str_val is not None:
            out["author"] = str_val
        elif section == "gcs":
            if key == "service_account_path" and str_val is not None:
                out["gcs_sa"] = str_val
            elif key == "endpoint" and str_val is not None:
                out["gcs_endpoint"] = str_val
            elif key == "skip_signature" and v_clean.lower() in ("true", "false"):
                out["gcs_skip_sig"] = v_clean.lower() == "true"
    return out


def _parse_repo_funes_toml(primary_root: pathlib.Path) -> Tuple[str, str]:
    """Return `('ABSENT'|'VALID'|'INVALID', raw_remote)` for `<primary>/.funes.toml` (`O_NOFOLLOW`)."""
    p = primary_root / ".funes.toml"
    try:
        st = os.lstat(str(p))
    except FileNotFoundError:
        return "ABSENT", ""
    except OSError:
        return "INVALID", ""
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "INVALID", ""
    opened = _open_regular_nofollow(p, 64 * 1024)
    if opened is None:
        return "INVALID", ""
    section: Optional[str] = None
    remote_val: Optional[str] = None
    for raw_line in opened[0].decode("utf-8", errors="replace").splitlines():
        s = _strip_toml_comment(raw_line).strip()
        if not s:
            continue
        if s.startswith("["):
            if s != "[memory]" or section is not None:
                return "INVALID", ""
            section = "memory"
            continue
        if section != "memory" or "=" not in s:
            return "INVALID", ""
        k_part, v_part = s.split("=", 1)
        if k_part.strip() != "remote" or remote_val is not None:
            return "INVALID", ""
        m_val = re.match(r'^\s*"([^"\\]*)"\s*$', v_part) or re.match(r"^\s*'([^']*)'\s*$", v_part)
        if not m_val:
            return "INVALID", ""
        remote_val = m_val.group(1).strip()
    if not remote_val:
        return "INVALID", ""
    return "VALID", remote_val


def _resolve_trust_and_target(
    primary_root: pathlib.Path,
    repo_id: str,
    fhome: pathlib.Path,
    local_cfg: Dict[str, Any],
) -> Tuple[str, str, str]:
    """Return `(trust_state, target_uri, push_mode)`.

    `trust_state` in `{'TRUSTED', 'BOUND_SAFE', 'UNTRUSTED', 'OVERRIDDEN', 'INVALID', 'UNCONFIGURED'}`.
    `push_mode` in `{'repo_remote', 'bound_scoped', ''}`.
    """
    if not local_cfg.get("valid", True):
        return "INVALID", "", ""
    aliases: Dict[str, str] = local_cfg["remotes"]
    repo_remotes: Dict[str, str] = local_cfg["repo_remotes"]

    def _expand(spec: str) -> str:
        return _canon_remote_uri(aliases.get(spec, spec))

    rt_state, rt_raw = _parse_repo_funes_toml(primary_root)
    if rt_state == "INVALID":
        return "INVALID", "", ""

    mapped_raw = repo_remotes.get(repo_id)
    local_uri = _expand(mapped_raw) if mapped_raw else ""

    if rt_state == "VALID":
        repo_toml_uri = _expand(rt_raw)
        if not repo_toml_uri:
            return "INVALID", "", ""
        if not local_uri:
            return "UNTRUSTED", repo_toml_uri, ""
        if repo_toml_uri != local_uri:
            return "OVERRIDDEN", local_uri, ""
        return "TRUSTED", local_uri, "repo_remote"

    # `.funes.toml` is ABSENT:
    if local_uri:
        return "TRUSTED", local_uri, "repo_remote"

    # Strictly gated host-bound fallback: ONLY when `.funes.toml` is ABSENT, `[repo_remotes]` is
    # empty, `$FUNES_HOME/bound` resolves to a valid remote URI, and a local receipt already exists.
    if not repo_remotes:
        bound_opened = _open_regular_nofollow(fhome / "bound", 4096)
        if bound_opened is not None:
            bound_spec = bound_opened[0].decode("utf-8", errors="replace").strip()
            if bound_spec and bound_spec != "local":
                bound_uri = _expand(bound_spec)
                if bound_uri:
                    for rel_cand in _receipt_rel_candidates(bound_uri):
                        rcpt = fhome / "pushed" / rel_cand
                        rcpt_opened = _open_regular_nofollow(rcpt, 16 * 1024 * 1024)
                        if rcpt_opened is not None and rcpt_opened[0].strip():
                            return "BOUND_SAFE", bound_uri, "bound_scoped"

    return "UNCONFIGURED", "", ""


def _find_safe_binary(name: str, env_override_var: str, forbidden_roots: Sequence[pathlib.Path]) -> Optional[str]:
    """Locate an executable safely, rejecting relative PATH entries, repo-local shims, or world-writable files."""
    euid = os.geteuid()
    candidates: List[pathlib.Path] = []
    override = os.environ.get(env_override_var, "").strip() if env_override_var else ""
    if override:
        p = pathlib.Path(override)
        if not p.is_absolute():
            return None
        candidates.append(p)
    else:
        raw_path = os.environ.get("PATH", "")
        for seg in raw_path.split(os.pathsep):
            if not seg or not os.path.isabs(seg):
                continue
            candidates.append(pathlib.Path(seg) / name)
        home = pathlib.Path.home()
        for fallback_dir in (
            home / ".local" / "bin",
            pathlib.Path("/opt/homebrew/bin"),
            pathlib.Path("/usr/local/bin"),
            home / "go" / "bin",
            pathlib.Path("/usr/bin"),
            pathlib.Path("/bin"),
        ):
            candidates.append(fallback_dir / name)

    forbidden_reals: List[str] = []
    for root in forbidden_roots:
        try:
            forbidden_reals.append(os.path.realpath(str(root)))
        except OSError:
            pass

    for cand in candidates:
        try:
            resolved = pathlib.Path(os.path.realpath(str(cand)))
            st = os.stat(str(resolved))
        except OSError:
            if override:
                return None
            continue
        if not stat.S_ISREG(st.st_mode) or not os.access(str(resolved), os.X_OK):
            if override:
                return None
            continue
        if (st.st_mode & 0o022) != 0:
            if override:
                return None
            continue
        if st.st_uid not in (0, euid):
            if override:
                return None
            continue
        res_s = str(resolved)
        inside_repo = False
        for froot in forbidden_reals:
            try:
                if os.path.commonpath([res_s, froot]) == froot:
                    inside_repo = True
                    break
            except ValueError:
                pass
        if inside_repo:
            if override:
                return None
            continue
        return res_s
    return None


def _has_author_identity(local_cfg: Dict[str, Any], repo_git_email: str) -> bool:
    if os.environ.get("FUNES_AUTHOR", "").strip():
        return True
    if local_cfg.get("author"):
        return True
    if repo_git_email:
        return True
    home = pathlib.Path.home()
    for gcfg in (home / ".gitconfig", home / ".config" / "git" / "config"):
        opened = _open_regular_nofollow(gcfg, MAX_CFG_BYTES)
        if opened is None:
            continue
        in_user = False
        for raw_line in opened[0].decode("utf-8", errors="replace").splitlines():
            s = raw_line.strip()
            if not s or s.startswith("#") or s.startswith(";"):
                continue
            if s.startswith("[") and s.endswith("]"):
                in_user = s[1:-1].strip().lower() == "user"
                continue
            if in_user and "=" in s:
                k, v = s.split("=", 1)
                if k.strip().lower() == "email" and v.strip().strip('"').strip("'"):
                    return True
    return False


def _credential_presence_and_mtime(target_uri: str, local_cfg: Dict[str, Any]) -> Tuple[bool, int]:
    """Return `(has_ambient_credentials, max_cred_mtime_ns)` in <1ms with zero subprocesses."""
    max_ns = 0

    def _stat_file(p: str) -> bool:
        nonlocal max_ns
        if not p:
            return False
        try:
            st = os.stat(p)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        if st.st_mtime_ns > max_ns:
            max_ns = st.st_mtime_ns
        return True

    if target_uri.startswith("gs://"):
        if os.environ.get("STORAGE_EMULATOR_HOST", "").strip():
            return True, 1
        if (os.environ.get("FUNES_GCS_ENDPOINT", "").strip() or local_cfg.get("gcs_endpoint")) and (
            os.environ.get("FUNES_GCS_SKIP_SIGNATURE", "").strip().lower() in ("1", "true", "yes")
            or os.environ.get("GOOGLE_SKIP_SIGNATURE", "").strip().lower() in ("1", "true", "yes")
            or local_cfg.get("gcs_skip_sig")
        ):
            return True, 1
        found = False
        for tok_var in ("GOOGLE_STORAGE_TOKEN", "GOOGLE_BEARER_TOKEN", "GOOGLE_SERVICE_ACCOUNT_KEY"):
            val = os.environ.get(tok_var, "").strip()
            if val:
                import hashlib

                found = True
                h = int(hashlib.sha256(val.encode("utf-8", errors="replace")).hexdigest()[:12], 16)
                max_ns = max(max_ns, h)
        for path_var in ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_SERVICE_ACCOUNT", "GOOGLE_SERVICE_ACCOUNT_PATH"):
            if _stat_file(os.environ.get(path_var, "").strip()):
                found = True
        if _stat_file(str(local_cfg.get("gcs_sa") or "")):
            found = True
        gcloud_dir = os.environ.get("CLOUDSDK_CONFIG", "").strip()
        adc = (
            pathlib.Path(gcloud_dir) / "application_default_credentials.json"
            if gcloud_dir
            else pathlib.Path.home() / ".config" / "gcloud" / "application_default_credentials.json"
        )
        if _stat_file(str(adc)):
            found = True
        return found, max_ns

    # Hugging Face Hub dataset remote:
    found_hf = False
    hf_tok = os.environ.get("HF_TOKEN", "").strip()
    if hf_tok:
        import hashlib

        found_hf = True
        max_ns = max(max_ns, int(hashlib.sha256(hf_tok.encode("utf-8", errors="replace")).hexdigest()[:12], 16))
    for p_candidate in (
        os.environ.get("HF_TOKEN_PATH", "").strip(),
        str(pathlib.Path(os.environ["HF_HOME"]) / "token") if os.environ.get("HF_HOME", "").strip() else "",
        str(pathlib.Path.home() / ".cache" / "huggingface" / "token"),
    ):
        if _stat_file(p_candidate):
            found_hf = True
    return found_hf, max_ns


def _list_live_linked_worktrees(common_dir: pathlib.Path, primary_root: pathlib.Path) -> List[pathlib.Path]:
    wts_dir = common_dir / "worktrees"
    if not _is_real_dir(wts_dir):
        return []
    live: List[pathlib.Path] = []
    seen: Set[str] = set()
    primary_s = os.path.realpath(str(primary_root))
    try:
        with os.scandir(str(wts_dir)) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return []
    for ent in entries:
        try:
            if ent.is_symlink() or not ent.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        gd_opened = _open_regular_nofollow(pathlib.Path(ent.path) / "gitdir", 4096)
        if gd_opened is None:
            continue
        raw_gitdir = gd_opened[0].decode("utf-8", errors="replace").strip()
        if not raw_gitdir:
            continue
        gd_p = pathlib.Path(raw_gitdir)
        if not gd_p.is_absolute():
            gd_p = pathlib.Path(ent.path) / gd_p
        wt_root = gd_p.parent if gd_p.name == ".git" else gd_p
        try:
            wt_real = os.path.realpath(str(wt_root))
        except OSError:
            continue
        if wt_real == primary_s or wt_real in seen:
            continue
        if _is_real_dir(pathlib.Path(wt_real)):
            seen.add(wt_real)
            live.append(pathlib.Path(wt_real))
    return live


def _live_worktree_transcript_max_ns(live_wts: Sequence[pathlib.Path]) -> int:
    if not live_wts:
        return 0
    home = pathlib.Path.home()
    env_claude = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    claude_projects = (pathlib.Path(env_claude) if env_claude else (home / ".claude")) / "projects"
    pi_sessions = home / ".pi" / "agent" / "sessions"
    gemini_root = home / ".gemini"

    claude_prefixes: Set[str] = set()
    pi_cores: Set[str] = set()
    wt_strs = [str(w) for w in live_wts]
    for w_s in wt_strs:
        variants = {w_s}
        for pa, pb in (("/private/var/", "/var/"), ("/private/tmp/", "/tmp/")):
            if w_s.startswith(pa):
                variants.add(pb + w_s[len(pa) :])
            elif w_s.startswith(pb):
                variants.add(pa + w_s[len(pb) :])
        for v in variants:
            m = re.sub(r"[^A-Za-z0-9]", "-", v.strip())
            if m.strip("-"):
                claude_prefixes.add(m)
            c = re.sub(r"[/\\:]", "-", v.strip().lstrip("/\\"))
            if c.strip("-"):
                pi_cores.add(c)

    max_ns = 0
    if _is_real_dir(claude_projects):
        try:
            with os.scandir(str(claude_projects)) as it:
                for ent in it:
                    if ent.is_symlink() or not ent.is_dir(follow_symlinks=False):
                        continue
                    if any(ent.name == mp or ent.name.startswith(mp + "-") for mp in claude_prefixes):
                        st_d = ent.stat(follow_symlinks=False)
                        max_ns = max(max_ns, st_d.st_mtime_ns)
                        with os.scandir(ent.path) as fit:
                            for fent in fit:
                                if not fent.is_symlink() and fent.name.endswith(".jsonl"):
                                    max_ns = max(max_ns, fent.stat(follow_symlinks=False).st_mtime_ns)
        except OSError:
            pass

    if _is_real_dir(pi_sessions):
        try:
            with os.scandir(str(pi_sessions)) as it:
                for ent in it:
                    if ent.is_symlink() or not ent.is_dir(follow_symlinks=False):
                        continue
                    if any(ent.name == f"--{c}--" or ent.name.startswith(f"--{c}-") for c in pi_cores):
                        max_ns = max(max_ns, ent.stat(follow_symlinks=False).st_mtime_ns)
                        with os.scandir(ent.path) as fit:
                            for fent in fit:
                                if not fent.is_symlink() and fent.name.endswith(".jsonl"):
                                    max_ns = max(max_ns, fent.stat(follow_symlinks=False).st_mtime_ns)
        except OSError:
            pass

    if _is_real_dir(gemini_root):
        for surf in _AGY_SURFACES:
            cwds_dir = gemini_root / surf / "plugin_data" / "funes" / "cwds"
            if not _is_real_dir(cwds_dir):
                continue
            try:
                with os.scandir(str(cwds_dir)) as it:
                    for ent in it:
                        if ent.is_symlink() or not ent.is_file(follow_symlinks=False):
                            continue
                        opened = _open_regular_nofollow(pathlib.Path(ent.path), 4096)
                        if opened is None:
                            continue
                        rcwd = opened[0].decode("utf-8", errors="replace").strip()
                        if any(rcwd == ws or rcwd.startswith(ws + "/") for ws in wt_strs):
                            max_ns = max(max_ns, opened[1].st_mtime_ns)
                            for bsurf in _AGY_SURFACES:
                                tp = (
                                    gemini_root
                                    / bsurf
                                    / "brain"
                                    / ent.name
                                    / ".system_generated"
                                    / "logs"
                                    / "transcript_full.jsonl"
                                )
                                try:
                                    st_t = os.lstat(str(tp))
                                    if stat.S_ISREG(st_t.st_mode) and not stat.S_ISLNK(st_t.st_mode):
                                        max_ns = max(max_ns, st_t.st_mtime_ns)
                                except OSError:
                                    pass
            except OSError:
                pass
    return max_ns


def _has_unindexed_spools(fhome: pathlib.Path) -> bool:
    spool_root = fhome / "spool"
    if not _is_real_dir(spool_root):
        return False
    for h_id in _HARNESS_SPOOLS:
        hdir = spool_root / h_id
        if not _is_real_dir(hdir):
            continue
        try:
            with os.scandir(str(hdir)) as it:
                for ent in it:
                    if (
                        ent.name.endswith(".funes.jsonl")
                        and not ent.is_symlink()
                        and ent.is_file(follow_symlinks=False)
                    ):
                        return True
        except OSError:
            continue
    return False


def _funes_file_sig(st: os.stat_result) -> str:
    sec = st.st_mtime_ns // 1_000_000_000
    nsec = st.st_mtime_ns % 1_000_000_000
    return f"{st.st_size}:{sec}.{nsec:09d}:{st.st_ino}"


def _has_unindexed_preserved_traces(common_dir: pathlib.Path, fhome: pathlib.Path) -> bool:
    traces_dir = common_dir / "secondmate-funes-traces"
    if not _is_real_dir(traces_dir):
        return False
    files: List[Tuple[str, os.stat_result]] = []
    try:
        with os.scandir(str(traces_dir)) as it:
            for ent in it:
                if (
                    ent.name.endswith(".funes.jsonl")
                    and not ent.is_symlink()
                    and ent.is_file(follow_symlinks=False)
                ):
                    st = ent.stat(follow_symlinks=False)
                    files.append((os.path.realpath(ent.path), st))
    except OSError:
        return False
    if not files:
        return False

    state_doc = _read_json_nofollow(fhome / "state.json", MAX_STATE_JSON_BYTES)
    sources = state_doc.get("sources") if isinstance(state_doc.get("sources"), dict) else {}
    for real_p, st in files:
        want_sig = _funes_file_sig(st)
        rec = sources.get(real_p)
        if not isinstance(rec, dict):
            # Also check un-realpathed key if funes stored raw path.
            raw_key = str(traces_dir / pathlib.Path(real_p).name)
            rec = sources.get(raw_key)
        if not isinstance(rec, dict):
            return True
        lvl = str(rec.get("level") or "")
        if rec.get("file_sig") != want_sig or lvl not in ("ToolResult", "tool_result"):
            return True
    return False


def _compute_audit_watermark(primary_root: pathlib.Path, common_dir: pathlib.Path) -> str:
    """Fast pure-Python watermark over primary `HEAD` commit + `<primary>/audit` directory metadata."""
    head_sig = ""
    head_opened = _open_regular_nofollow(common_dir / "HEAD", 1024)
    if head_opened is not None:
        raw_head = head_opened[0].decode("utf-8", errors="replace").strip()
        if raw_head.startswith("ref:"):
            ref_rel = raw_head[4:].strip().lstrip("/")
            ref_opened = _open_regular_nofollow(common_dir / ref_rel, 1024)
            if ref_opened is not None:
                head_sig = ref_opened[0].decode("utf-8", errors="replace").strip()
            else:
                pr = common_dir / "packed-refs"
                try:
                    st_pr = os.lstat(str(pr))
                    head_sig = f"{raw_head}:packed:{st_pr.st_mtime_ns}"
                except OSError:
                    head_sig = raw_head
        else:
            head_sig = raw_head

    audit_dir = primary_root / "audit"
    if not _is_real_dir(audit_dir):
        # Only track `HEAD` changes when an `audit` directory exists or was previously observed.
        return f"no-audit:{head_sig}"

    parts: List[str] = [f"head:{head_sig}"]
    for sub in (
        audit_dir,
        audit_dir / "decision",
        audit_dir / "flow",
        audit_dir / "reviews",
        audit_dir / "events",
    ):
        if not _is_real_dir(sub):
            continue
        try:
            st_s = os.lstat(str(sub))
            count = 0
            max_ns = st_s.st_mtime_ns
            with os.scandir(str(sub)) as it:
                for ent in it:
                    count += 1
                    if not ent.is_symlink():
                        st_e = ent.stat(follow_symlinks=False)
                        max_ns = max(max_ns, st_e.st_mtime_ns)
                        if sub.name == "events" and ent.is_dir(follow_symlinks=False):
                            with os.scandir(ent.path) as eit:
                                for e2 in eit:
                                    count += 1
                                    if not e2.is_symlink():
                                        max_ns = max(max_ns, e2.stat(follow_symlinks=False).st_mtime_ns)
            parts.append(f"{sub.name}:{count}:{max_ns}")
        except OSError:
            continue
    return "|".join(parts)


def _lance_versions_mtime_ns(fhome: pathlib.Path) -> int:
    vdir = fhome / "memory" / "chunks.lance" / "_versions"
    try:
        st = os.lstat(str(vdir))
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            return st.st_mtime_ns
    except OSError:
        pass
    return 0


def _receipt_is_fresh(fhome: pathlib.Path, target_uri: str, now_epoch: float) -> bool:
    for rel in _receipt_rel_candidates(target_uri):
        rcpt = fhome / "pushed" / rel
        rcpt_opened = _open_regular_nofollow(rcpt, 16 * 1024 * 1024)
        if rcpt_opened is None or not rcpt_opened[0].strip():
            continue
        ver_doc = _read_json_nofollow(fhome / "pushed" / ".verified" / rel, 64 * 1024)
        checked = ver_doc.get("verified_at_epoch_secs")
        if not isinstance(checked, (int, float)) or isinstance(checked, bool):
            continue
        elapsed = now_epoch - float(checked)
        if 0.0 <= elapsed <= float(VERIFIED_TTL_SECS):
            return True
    return False


def _evaluate_layer0(
    start_dir: str,
    fhome: pathlib.Path,
    hook_transcript_path: Optional[str] = None,
    flush_now: bool = False,
) -> Dict[str, Any]:
    """Pure-Python Layer-0 trust + credential + local-diff evaluation (<5ms, 0 subprocesses)."""
    now = time.time()
    env_auto = os.environ.get("SM_FUNES_AUTO_SYNC", "").strip()
    if env_auto == "0":
        return {"action": "skip", "reason": "auto_sync_disabled"}

    env_mem = os.environ.get("SM_FUNES_MEMORY", "")
    if env_mem == "0":
        return {"action": "skip", "reason": "memory_disabled"}
    if env_mem not in ("", "1"):
        return {"action": "invalid_env", "reason": f"invalid SM_FUNES_MEMORY={env_mem!r}"}

    git_ctx = _pure_python_discover_git(start_dir)
    if git_ctx is None:
        return {"action": "skip", "reason": "not_git_repo"}
    checkout_root, primary_root, _git_dir, common_dir = git_ctx

    repo_ident, repo_id, repo_email = _parse_git_config_origin_and_email(common_dir)
    if not repo_id:
        return {"action": "skip", "reason": "no_origin", "primary_root": str(primary_root)}

    local_cfg = _parse_funes_local_config(fhome)
    trust_state, target_uri, push_mode = _resolve_trust_and_target(primary_root, repo_id, fhome, local_cfg)
    slug = _repo_slug(repo_id)
    auto_dir = fhome / "auto-sync"
    state_path = auto_dir / f"{slug}.json"
    prev_state = _read_json_nofollow(state_path)

    if trust_state in ("UNTRUSTED", "OVERRIDDEN", "INVALID"):
        mapped_status = {
            "UNTRUSTED": "untrusted",
            "OVERRIDDEN": "overridden",
            "INVALID": "error",
        }[trust_state]
        if prev_state.get("last_status") != mapped_status:
            updated = dict(prev_state)
            updated.update(
                {
                    "repo_id": repo_id,
                    "repo_ident": repo_ident,
                    "target_uri": target_uri,
                    "last_status": mapped_status,
                    "last_check_ts": _utc_now_iso(),
                }
            )
            _atomic_write_json_nofollow(state_path, updated)
        return {
            "action": "advisory",
            "status": mapped_status,
            "repo_id": repo_id,
            "target_uri": target_uri,
            "primary_root": str(primary_root),
        }

    if trust_state == "UNCONFIGURED":
        return {"action": "skip", "reason": "unconfigured", "repo_id": repo_id, "primary_root": str(primary_root)}

    # Trusted target (`TRUSTED` or `BOUND_SAFE`): verify safe binaries, author, and ambient creds.
    forbidden = [primary_root, checkout_root]
    funes_bin = _find_safe_binary("funes", "SM_FUNES_BIN", forbidden)
    thog_bin = _find_safe_binary("trufflehog", "FUNES_TRUFFLEHOG", forbidden)
    if not funes_bin or not thog_bin:
        return {
            "action": "skip",
            "reason": "missing_binaries",
            "repo_id": repo_id,
            "target_uri": target_uri,
            "primary_root": str(primary_root),
            "prev_status": str(prev_state.get("last_status") or ""),
        }

    if not _has_author_identity(local_cfg, repo_email):
        return {
            "action": "skip",
            "reason": "missing_author",
            "repo_id": repo_id,
            "target_uri": target_uri,
            "primary_root": str(primary_root),
            "prev_status": str(prev_state.get("last_status") or ""),
        }

    has_creds, cred_mtime_ns = _credential_presence_and_mtime(target_uri, local_cfg)
    if not has_creds:
        return {
            "action": "skip",
            "reason": "missing_credentials",
            "repo_id": repo_id,
            "target_uri": target_uri,
            "primary_root": str(primary_root),
            "prev_status": str(prev_state.get("last_status") or ""),
        }

    prev_status = str(prev_state.get("last_status") or "")
    next_retry = float(prev_state.get("next_retry_epoch") or 0.0)
    prev_cred_ns = int(prev_state.get("cred_mtime_ns") or 0)
    creds_refreshed = prev_status == "auth_expired" and cred_mtime_ns != prev_cred_ns
    if prev_status == "auth_expired" and now < next_retry and not creds_refreshed:
        return {
            "action": "advisory",
            "status": "auth_expired",
            "repo_id": repo_id,
            "target_uri": target_uri,
            "primary_root": str(primary_root),
        }
    if prev_status == "offline" and not flush_now and now < next_retry:
        return {
            "action": "skip",
            "reason": "offline_backoff",
            "repo_id": repo_id,
            "target_uri": target_uri,
            "primary_root": str(primary_root),
        }
    if prev_status == "error" and not flush_now and now < next_retry:
        return {
            "action": "skip",
            "reason": "error_backoff",
            "repo_id": repo_id,
            "target_uri": target_uri,
            "primary_root": str(primary_root),
        }

    # Stage-A local diff check:
    pend_doc = _read_json_nofollow(auto_dir / f"{slug}.pending")
    pending_unsynced = int(pend_doc.get("dirty_gen") or 0) > int(pend_doc.get("synced_gen") or 0)
    prior_failed = prev_status in ("offline", "auth_expired", "error")

    has_spool = _has_unindexed_spools(fhome)
    hook_t_ns = 0
    if hook_transcript_path:
        try:
            st_ht = os.lstat(hook_transcript_path)
            if stat.S_ISREG(st_ht.st_mode) and not stat.S_ISLNK(st_ht.st_mode):
                hook_t_ns = st_ht.st_mtime_ns
        except OSError:
            pass
    hook_t_changed = hook_t_ns > int(prev_state.get("hook_transcript_ns") or 0)

    unindexed_preserved = _has_unindexed_preserved_traces(common_dir, fhome)
    live_wts = _list_live_linked_worktrees(common_dir, primary_root)
    live_wt_ns = _live_worktree_transcript_max_ns(live_wts)
    live_wt_changed = live_wt_ns > int(prev_state.get("wt_scan_ns") or 0)

    audit_sig = _compute_audit_watermark(primary_root, common_dir)
    prev_audit_sig = str(prev_state.get("audit_sig") or "")
    audit_exists = not audit_sig.startswith("no-audit:")
    audit_changed = audit_exists and (audit_sig != prev_audit_sig)

    lance_ns = _lance_versions_mtime_ns(fhome)
    prev_lance_ns = int(prev_state.get("last_lance_versions_ns") or 0)
    receipt_fresh = _receipt_is_fresh(fhome, target_uri, now)

    new_sources = has_spool or hook_t_changed or unindexed_preserved or live_wt_changed or audit_changed
    if prev_status == "secret_held":
        # Suppress repeated TruffleHog/worker wakeups on quarantined rows until either new traces
        # arrive or `funes scrub` rewrites local Lance (`lance_ns != prev_lance_ns`).
        diff = new_sources or (lance_ns != prev_lance_ns)
        if not diff:
            return {
                "action": "advisory",
                "status": "secret_held",
                "repo_id": repo_id,
                "target_uri": target_uri,
                "primary_root": str(primary_root),
            }
    else:
        diff = (
            new_sources
            or pending_unsynced
            or prior_failed
            or (lance_ns > prev_lance_ns)
            or (lance_ns > 0 and not receipt_fresh)
        )

    if not diff:
        return {
            "action": "noop",
            "repo_id": repo_id,
            "target_uri": target_uri,
            "primary_root": str(primary_root),
            "prev_status": prev_status,
        }

    effective_prev = "" if creds_refreshed else prev_status
    return {
        "action": "spawn",
        "repo_id": repo_id,
        "repo_ident": repo_ident,
        "slug": slug,
        "target_uri": target_uri,
        "push_mode": push_mode,
        "primary_root": str(primary_root),
        "common_dir": str(common_dir),
        "funes_bin": funes_bin,
        "thog_bin": thog_bin,
        "cred_mtime_ns": cred_mtime_ns,
        "hook_transcript_ns": hook_t_ns,
        "prev_status": effective_prev,
    }


def _spawn_detached_worker_proc(primary_root: str) -> bool:
    import subprocess

    worker_env = os.environ.copy()
    worker_env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        subprocess.Popen(
            [sys.executable, "-B", "-S", os.path.abspath(__file__), "--worker", "--repo", primary_root],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=worker_env,
        )
        return True
    except OSError:
        return False


def _bump_pending_and_maybe_spawn(
    fhome: pathlib.Path,
    slug: str,
    primary_root: str,
    flush_now: bool,
    hook_transcript_ns: int = 0,
) -> bool:
    """Atomically bump `dirty_gen` under `.pending.lock` and detach `--worker` if none holds `.lock`.

    Probing `<slug>.lock` with `LOCK_NB` *while still holding* `.pending.lock` (paired with
    `_run_worker` unlocking `<slug>.lock` inside `.pending.lock`) closes the handoff race window
    with zero deadlock risk.
    """
    auto_dir = fhome / "auto-sync"
    locks_dir = auto_dir / "locks"
    if not _ensure_private_dir(auto_dir) or not _ensure_private_dir(locks_dir):
        return False

    plock_fd = _open_lock_fd_nofollow(locks_dir / f"{slug}.pending.lock", nonblocking=False)
    if plock_fd is None:
        return False
    should_spawn = False
    try:
        pending_path = auto_dir / f"{slug}.pending"
        doc = _read_json_nofollow(pending_path)
        now = time.time()
        synced_gen = int(doc.get("synced_gen") or 0)
        dirty_gen = int(doc.get("dirty_gen") or 0) + 1
        first_dirty = float(doc.get("first_dirty_ts") or 0.0)
        if dirty_gen == synced_gen + 1 or first_dirty <= 0.0:
            first_dirty = now
        new_doc = {
            "dirty_gen": dirty_gen,
            "synced_gen": synced_gen,
            "first_dirty_ts": first_dirty,
            "last_dirty_ts": now,
            "flush_now": bool(doc.get("flush_now")) or flush_now,
            "hook_transcript_ns": max(int(doc.get("hook_transcript_ns") or 0), hook_transcript_ns),
        }
        _atomic_write_json_nofollow(pending_path, new_doc)

        wlock_path = locks_dir / f"{slug}.lock"
        test_fd = _open_lock_fd_nofollow(wlock_path, nonblocking=True)
        if test_fd is not None:
            should_spawn = True
            try:
                fcntl.flock(test_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(test_fd)
    finally:
        try:
            fcntl.flock(plock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(plock_fd)

    if not should_spawn:
        return False
    return _spawn_detached_worker_proc(primary_root)


def _scrubbed_worker_env(funes_home: pathlib.Path, thog_bin: str) -> Dict[str, str]:
    env = os.environ.copy()
    for k in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "RUST_LOG",
        "RUST_BACKTRACE",
    ):
        env.pop(k, None)
    env["FUNES_HOME"] = str(funes_home)
    env["FUNES_TRUFFLEHOG"] = thog_bin
    env["FUNES_NO_TELEMETRY"] = "1"
    env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["CLOUDSDK_CORE_DISABLE_PROMPTS"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_bounded_cmd(
    cmd: Sequence[str],
    *,
    cwd: str,
    env: Dict[str, str],
    timeout_secs: float,
) -> Tuple[int, str, bool]:
    """Run a child command in its own process group with a hard SIGTERM -> SIGKILL deadline."""
    import signal
    import subprocess

    try:
        proc = subprocess.Popen(
            list(cmd),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        return 127, str(exc), False

    try:
        out_b, _ = proc.communicate(timeout=timeout_secs)
        return proc.returncode, out_b.decode("utf-8", errors="replace"), False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            out_b, _ = proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            out_b, _ = proc.communicate()
        return 124, out_b.decode("utf-8", errors="replace") + "\n[auto-sync timeout]", True


def _read_pending_atomic(fhome: pathlib.Path, slug: str) -> Dict[str, Any]:
    auto_dir = fhome / "auto-sync"
    plock_fd = _open_lock_fd_nofollow(auto_dir / "locks" / f"{slug}.pending.lock", nonblocking=False)
    if plock_fd is None:
        return _read_json_nofollow(auto_dir / f"{slug}.pending")
    try:
        return _read_json_nofollow(auto_dir / f"{slug}.pending")
    finally:
        try:
            fcntl.flock(plock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(plock_fd)


def _update_pending_atomic(fhome: pathlib.Path, slug: str, fn) -> Dict[str, Any]:
    auto_dir = fhome / "auto-sync"
    plock_fd = _open_lock_fd_nofollow(auto_dir / "locks" / f"{slug}.pending.lock", nonblocking=False)
    if plock_fd is None:
        return {}
    try:
        p = auto_dir / f"{slug}.pending"
        doc = _read_json_nofollow(p)
        updated = fn(dict(doc))
        _atomic_write_json_nofollow(p, updated)
        return updated
    finally:
        try:
            fcntl.flock(plock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(plock_fd)


def _detect_funes_capabilities(funes_bin: str, cwd: str, env: Dict[str, str]) -> Dict[str, bool]:
    caps = {
        "index_wait_lock": False,
        "index_repair_repos": False,
        "push_if_ahead": False,
        "push_probe_timeout": False,
    }
    rc_i, out_i, _ = _run_bounded_cmd([funes_bin, "index", "--help"], cwd=cwd, env=env, timeout_secs=5.0)
    if rc_i == 0:
        caps["index_wait_lock"] = "--wait-lock" in out_i
        caps["index_repair_repos"] = "--repair-repos" in out_i
    rc_p, out_p, _ = _run_bounded_cmd([funes_bin, "push", "--help"], cwd=cwd, env=env, timeout_secs=5.0)
    if rc_p == 0:
        caps["push_if_ahead"] = "--if-ahead" in out_p
        caps["push_probe_timeout"] = "--probe-timeout-ms" in out_p
    return caps


def _run_worker(raw_repo: str) -> int:
    if os.environ.get("SM_FUNES_AUTO_SYNC", "").strip() == "0":
        return 0
    env_mem = os.environ.get("SM_FUNES_MEMORY", "")
    if env_mem == "0":
        return 0
    if env_mem not in ("", "1"):
        sys.stderr.write(f"auto-sync-memory: invalid SM_FUNES_MEMORY={env_mem!r}; expected unset, 0, or 1\n")
        return 2

    fhome = _funes_home()
    git_ctx = _pure_python_discover_git(raw_repo)
    if git_ctx is None:
        return 0
    checkout_root, primary_root, _git_dir, common_dir = git_ctx
    repo_ident, repo_id, repo_email = _parse_git_config_origin_and_email(common_dir)
    if not repo_id:
        return 0

    slug = _repo_slug(repo_id)
    auto_dir = fhome / "auto-sync"
    locks_dir = auto_dir / "locks"
    logs_dir = auto_dir / "logs"
    if not (_ensure_private_dir(auto_dir) and _ensure_private_dir(locks_dir) and _ensure_private_dir(logs_dir)):
        return 0

    wlock_fd = _open_lock_fd_nofollow(locks_dir / f"{slug}.lock", nonblocking=True)
    if wlock_fd is None:
        return 0

    log_path = logs_dir / f"{slug}.log"
    state_path = auto_dir / f"{slug}.json"
    script_dir = pathlib.Path(__file__).resolve().parent

    quiet_secs = DEFAULT_QUIET_SECS
    try:
        if os.environ.get("SM_AUTO_SYNC_QUIET_SECS", "").strip():
            quiet_secs = max(0.0, float(os.environ["SM_AUTO_SYNC_QUIET_SECS"]))
    except ValueError:
        pass
    max_batch_secs = DEFAULT_MAX_BATCH_SECS
    try:
        if os.environ.get("SM_AUTO_SYNC_MAX_BATCH_SECS", "").strip():
            max_batch_secs = max(quiet_secs, float(os.environ["SM_AUTO_SYNC_MAX_BATCH_SECS"]))
    except ValueError:
        pass
    push_timeout_secs = float(DEFAULT_PUSH_TIMEOUT_SECS)
    try:
        if os.environ.get("SM_AUTO_SYNC_PUSH_TIMEOUT_SECS", "").strip():
            push_timeout_secs = max(5.0, float(os.environ["SM_AUTO_SYNC_PUSH_TIMEOUT_SECS"]))
    except ValueError:
        pass

    caps_cache: Optional[Dict[str, bool]] = None

    try:
        for _pass_idx in range(3):
            pend = _read_pending_atomic(fhome, slug)
            if int(pend.get("dirty_gen") or 0) <= int(pend.get("synced_gen") or 0) and _pass_idx > 0:
                break

            # Coalescing wait (0s when `flush_now` is set):
            while True:
                pend = _read_pending_atomic(fhome, slug)
                if bool(pend.get("flush_now")):
                    break
                now = time.time()
                last_d = float(pend.get("last_dirty_ts") or now)
                first_d = float(pend.get("first_dirty_ts") or last_d)
                if (now - last_d) >= quiet_secs or (now - first_d) >= max_batch_secs:
                    break
                time.sleep(min(0.25, max(0.02, quiet_secs - (now - last_d))))

            snap = _update_pending_atomic(
                fhome,
                slug,
                lambda d: {**d, "flush_now": False, "dirty_gen": max(1, int(d.get("dirty_gen") or 1))},
            )
            pass_gen = int(snap.get("dirty_gen") or 1)
            hook_t_ns = int(snap.get("hook_transcript_ns") or 0)

            # Re-verify trust & binaries immediately before indexing/pushing (TOCTOU defense):
            local_cfg = _parse_funes_local_config(fhome)
            trust_state, target_uri, push_mode = _resolve_trust_and_target(primary_root, repo_id, fhome, local_cfg)
            if trust_state not in ("TRUSTED", "BOUND_SAFE"):
                bad_status = {
                    "UNTRUSTED": "untrusted",
                    "OVERRIDDEN": "overridden",
                }.get(trust_state, "error")
                prev = _read_json_nofollow(state_path)
                prev.update(
                    {
                        "repo_id": repo_id,
                        "repo_ident": repo_ident,
                        "target_uri": target_uri,
                        "last_status": bad_status,
                        "last_check_ts": _utc_now_iso(),
                    }
                )
                _atomic_write_json_nofollow(state_path, prev)
                _append_rotated_log(log_path, f"aborted worker pass: trust_state={trust_state}")
                break

            forbidden = [primary_root, checkout_root]
            funes_bin = _find_safe_binary("funes", "SM_FUNES_BIN", forbidden)
            thog_bin = _find_safe_binary("trufflehog", "FUNES_TRUFFLEHOG", forbidden)
            if not funes_bin or not thog_bin or not _has_author_identity(local_cfg, repo_email):
                _append_rotated_log(log_path, "aborted worker pass: missing funes/trufflehog binary or author")
                break
            has_creds, cred_mtime_ns = _credential_presence_and_mtime(target_uri, local_cfg)
            if not has_creds:
                _append_rotated_log(log_path, "aborted worker pass: missing ambient credentials")
                break

            w_env = _scrubbed_worker_env(fhome, thog_bin)
            if caps_cache is None:
                caps_cache = _detect_funes_capabilities(funes_bin, str(primary_root), w_env)

            # 1. Harvest live linked worktrees (`--keep-live-cwd` preserves task clustering):
            live_wts = _list_live_linked_worktrees(common_dir, primary_root)
            wt_scan_ns_before = _live_worktree_transcript_max_ns(live_wts)
            wt_harvest_ok = True
            pwt_script = script_dir / "preserve-worktree-traces.py"
            if pwt_script.is_file():
                for wt_dir in live_wts:
                    rc_pwt, _, _ = _run_bounded_cmd(
                        [
                            sys.executable,
                            "-B",
                            "-S",
                            str(pwt_script),
                            "--repo",
                            str(primary_root),
                            "--worktree",
                            str(wt_dir),
                            "--funes-home",
                            str(fhome),
                            "--keep-live-cwd",
                            "--force",
                            "--json",
                        ],
                        cwd=str(primary_root),
                        env=w_env,
                        timeout_secs=30.0,
                    )
                    if rc_pwt != 0:
                        wt_harvest_ok = False

            # 2. Convert committed + working-tree `audit/` records if changed:
            audit_sig_before = _compute_audit_watermark(primary_root, common_dir)
            prev_state = _read_json_nofollow(state_path)
            audit_script = script_dir / "audit-to-funes.py"
            audit_dirs_to_index: List[pathlib.Path] = []
            audit_convert_ok = True
            if (
                audit_script.is_file()
                and not audit_sig_before.startswith("no-audit:")
                and audit_sig_before != str(prev_state.get("audit_sig") or "")
            ):
                git_audit_out = common_dir / "secondmate-funes-audit"
                rc_ag, out_ag, _ = _run_bounded_cmd(
                    [
                        sys.executable,
                        "-B",
                        "-S",
                        str(audit_script),
                        "--repo",
                        str(primary_root),
                        "--source",
                        "git",
                        "--ref",
                        "HEAD",
                        "--out",
                        str(git_audit_out),
                        "--json",
                    ],
                    cwd=str(primary_root),
                    env=w_env,
                    timeout_secs=30.0,
                )
                if rc_ag == 0:
                    try:
                        if int(json.loads(out_ag).get("files") or 0) > 0:
                            audit_dirs_to_index.append(git_audit_out)
                    except (ValueError, TypeError):
                        audit_convert_ok = False
                else:
                    audit_convert_ok = False

                if _is_real_dir(primary_root / "audit"):
                    wt_audit_out = common_dir / "secondmate-funes-audit-wt"
                    rc_aw, out_aw, _ = _run_bounded_cmd(
                        [
                            sys.executable,
                            "-B",
                            "-S",
                            str(audit_script),
                            "--repo",
                            str(primary_root),
                            "--source",
                            "worktree",
                            "--out",
                            str(wt_audit_out),
                            "--json",
                        ],
                        cwd=str(primary_root),
                        env=w_env,
                        timeout_secs=30.0,
                    )
                    if rc_aw == 0:
                        try:
                            if int(json.loads(out_aw).get("files") or 0) > 0:
                                audit_dirs_to_index.append(wt_audit_out)
                        except (ValueError, TypeError):
                            audit_convert_ok = False
                    else:
                        audit_convert_ok = False

            # 3. Run local `funes index` across staged audit dirs, unindexed preserved traces, and spools:
            had_busy = False
            idx_wait_flags = ["--wait-lock", "30"] if caps_cache["index_wait_lock"] else []

            def _run_index(extra_args: Sequence[str]) -> None:
                nonlocal had_busy
                cmd = [funes_bin, "index", *extra_args, *idx_wait_flags, "--yes"]
                rc_idx, out_idx, timed_out = _run_bounded_cmd(
                    cmd, cwd=str(primary_root), env=w_env, timeout_secs=90.0
                )
                if rc_idx == 75 or timed_out:
                    had_busy = True
                elif rc_idx != 0:
                    _append_rotated_log(log_path, f"index exited {rc_idx}: {out_idx.strip()[:240]}")

            for adir in audit_dirs_to_index:
                _run_index([str(adir)])

            if _has_unindexed_preserved_traces(common_dir, fhome):
                _run_index([str(common_dir / "secondmate-funes-traces")])

            for h_id in _HARNESS_SPOOLS:
                hdir = fhome / "spool" / h_id
                if _is_real_dir(hdir):
                    try:
                        has_any = any(
                            e.name.endswith(".funes.jsonl")
                            and not e.is_symlink()
                            and e.is_file(follow_symlinks=False)
                            for e in os.scandir(str(hdir))
                        )
                    except OSError:
                        has_any = False
                    if has_any:
                        _run_index(["--harness", h_id])

            if caps_cache["index_repair_repos"] and (fhome / "repo-map.json").is_file():
                _run_index(["--repair-repos"])

            # 4. Run bounded `funes push` (wrapped with `caffeinate -i` on macOS):
            push_cmd: List[str] = []
            if sys.platform == "darwin" and os.path.isfile("/usr/bin/caffeinate") and os.access("/usr/bin/caffeinate", os.X_OK):
                push_cmd.extend(["/usr/bin/caffeinate", "-i", "-t", str(int(push_timeout_secs))])
            push_cmd.append(funes_bin)
            push_cmd.append("push")
            if push_mode == "repo_remote":
                push_cmd.append("--current-repo")
                if caps_cache["push_if_ahead"]:
                    push_cmd.append("--if-ahead")
                else:
                    push_cmd.append("--yes")
            else:
                push_cmd.extend([target_uri, "--repo", repo_ident])
                if caps_cache["push_if_ahead"]:
                    push_cmd.append("--if-ahead")
                push_cmd.append("--yes")
            if caps_cache["push_probe_timeout"]:
                push_cmd.extend(["--probe-timeout-ms", str(DEFAULT_PROBE_TIMEOUT_MS)])

            rc_push, out_push, push_timed_out = _run_bounded_cmd(
                push_cmd,
                cwd=str(primary_root),
                env=w_env,
                timeout_secs=push_timeout_secs,
            )

            lower_out = out_push.lower()
            in_flight_skipped = "in flight — skipped" in lower_out or "in flight - skipped" in lower_out
            held_secret = rc_push == 2 or bool(re.search(r"held back \d+ row\(s\).*secret", lower_out))

            now_epoch = time.time()
            now_iso = _utc_now_iso()
            cur_state = _read_json_nofollow(state_path)
            fail_streak = int(cur_state.get("consecutive_failures") or 0)
            next_retry_epoch = 0.0

            if in_flight_skipped:
                last_status = str(cur_state.get("last_status") or "never")
                _append_rotated_log(log_path, "push skipped (another push in flight); will retry trailing pass")
            elif held_secret and rc_push in (0, 2):
                last_status = "secret_held"
                fail_streak = 0
                _append_rotated_log(log_path, f"secret_held (rc={rc_push}): {out_push.strip()[:240]}")
            elif rc_push == 0:
                fail_streak = 0
                if "already up to date" in lower_out or "nothing indexed" in lower_out or "nothing to publish" in lower_out:
                    last_status = "noop"
                else:
                    last_status = "ok"
                    cur_state["last_push_ts"] = now_iso
                _append_rotated_log(log_path, f"{last_status}: {out_push.strip()[:240]}")
            else:
                fail_streak += 1
                if any(
                    phrase in lower_out
                    for phrase in (
                        "not authorized",
                        "read-only for your",
                        "application-default login",
                        "check your hf token",
                        "401 unauthorized",
                        "403 forbidden",
                    )
                ):
                    last_status = "auth_expired"
                    next_retry_epoch = now_epoch + 300.0
                elif push_timed_out or any(
                    phrase in lower_out
                    for phrase in ("unreachable", "timed out", "timeout", "offline", "connection")
                ):
                    last_status = "offline"
                    backoff = min(300.0, 30.0 * (2 ** min(fail_streak - 1, 4)))
                    next_retry_epoch = now_epoch + backoff
                else:
                    last_status = "error"
                    next_retry_epoch = now_epoch + 60.0
                _append_rotated_log(log_path, f"{last_status} (rc={rc_push}): {out_push.strip()[:300]}")

            push_accounted = (
                not had_busy
                and not in_flight_skipped
                and last_status in ("ok", "noop", "secret_held")
            )
            lance_after_ns = _lance_versions_mtime_ns(fhome)
            cur_state.update(
                {
                    "repo_id": repo_id,
                    "repo_ident": repo_ident,
                    "target_uri": target_uri,
                    "push_mode": push_mode,
                    "last_status": last_status,
                    "last_check_ts": now_iso,
                    "consecutive_failures": fail_streak,
                    "next_retry_epoch": next_retry_epoch,
                    "cred_mtime_ns": cred_mtime_ns,
                }
            )
            # Only advance source/Lance watermarks when their stage actually succeeded so failed,
            # busy, or `in flight — skipped` passes never strand unpushed chunks as `noop`!
            if push_accounted:
                cur_state["last_lance_versions_ns"] = lance_after_ns
            if wt_harvest_ok and not had_busy:
                cur_state["wt_scan_ns"] = max(int(cur_state.get("wt_scan_ns") or 0), wt_scan_ns_before)
            if not had_busy:
                cur_state["hook_transcript_ns"] = max(int(cur_state.get("hook_transcript_ns") or 0), hook_t_ns)
            if audit_convert_ok and not had_busy:
                cur_state["audit_sig"] = audit_sig_before
            _atomic_write_json_nofollow(state_path, cur_state)

            if push_accounted:
                _update_pending_atomic(
                    fhome,
                    slug,
                    lambda d: {**d, "synced_gen": max(int(d.get("synced_gen") or 0), pass_gen)},
                )
            elif (in_flight_skipped or had_busy) and _pass_idx < 2:
                try:
                    busy_sleep = max(0.05, min(10.0, float(os.environ.get("SM_AUTO_SYNC_BUSY_RETRY_SECS", "2.0"))))
                except ValueError:
                    busy_sleep = 2.0
                time.sleep(busy_sleep)
                continue
            elif last_status in ("offline", "auth_expired", "error"):
                break

            # Synchronize worker exit / continuation under `.pending.lock` so a concurrent
            # `_bump_pending_and_maybe_spawn` can never observe `wlock_fd` still held after we
            # decided to stop looping! Only spawn a successor when `push_accounted and still_dirty`
            # so 3 consecutive `in_flight_skipped` / `had_busy` passes exit cleanly without an
            # infinite daemon respawn loop (leaving `dirty_gen > synced_gen` for the next hook).
            spawn_successor = False
            plock_fd = _open_lock_fd_nofollow(locks_dir / f"{slug}.pending.lock", nonblocking=False)
            if plock_fd is not None:
                try:
                    after_pend = _read_json_nofollow(auto_dir / f"{slug}.pending")
                    still_dirty = int(after_pend.get("dirty_gen") or 0) > int(after_pend.get("synced_gen") or 0)
                    if push_accounted and still_dirty and _pass_idx < 2:
                        continue
                    # Releasing `wlock_fd` inside `.pending.lock` guarantees race-free handoff:
                    try:
                        fcntl.flock(wlock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                    os.close(wlock_fd)
                    wlock_fd = -1
                    if push_accounted and still_dirty:
                        spawn_successor = True
                finally:
                    try:
                        fcntl.flock(plock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                    os.close(plock_fd)
            if spawn_successor:
                _spawn_detached_worker_proc(str(primary_root))
            break
    finally:
        if wlock_fd >= 0:
            try:
                fcntl.flock(wlock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(wlock_fd)
    return 0


def _read_hook_stdin_payload() -> Dict[str, Any]:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
        if not raw or len(raw) > MAX_STDIN_BYTES:
            return {}
        val = json.loads(raw.decode("utf-8", errors="replace"))
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def _extract_payload_cwd_and_transcript(payload: Dict[str, Any], fallback_repo: Optional[str]) -> Tuple[str, Optional[str]]:
    cwd = ""
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        cwd = raw_cwd.strip()
    else:
        wpaths = payload.get("workspacePaths")
        if isinstance(wpaths, list):
            for item in wpaths:
                if isinstance(item, str) and item.strip():
                    cwd = item.strip()
                    break
    if not cwd:
        cwd = fallback_repo if fallback_repo else os.getcwd()

    tpath: Optional[str] = None
    for key in ("transcript_path", "transcriptPath"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            cand = val.strip()
            if cand.endswith("/.system_generated/logs/transcript.jsonl"):
                cand = cand[: -len(".jsonl")] + "_full.jsonl"
            tpath = cand
            break
    return cwd, tpath


def _is_agy_hook(hook_mode: str, payload: Dict[str, Any]) -> bool:
    if hook_mode == "agy":
        return True
    if os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip():
        return False
    return any(k in payload for k in ("workspacePaths", "trajectoryId", "transcriptPath"))


def _sanitize_terminal_inline(raw: str, max_chars: int = 160) -> str:
    cleaned = "".join(ch for ch in raw if not unicodedata.category(ch).startswith("C"))
    return cleaned[:max_chars].strip()


def _advisory_line(repo_id: str, status: str, target_uri: str) -> str:
    safe_repo = _sanitize_terminal_inline(repo_id, 120) or "repo"
    safe_uri = _sanitize_terminal_inline(target_uri, 160)
    if status == "secret_held":
        return f"secondmate funes auto-sync [{safe_repo}]: secret_held — rows with secrets held back; run `funes scrub`."
    if status == "auth_expired":
        return f"secondmate funes auto-sync [{safe_repo}]: auth_expired on {safe_uri or 'remote'} — refresh cloud ADC credentials or HF_TOKEN."
    if status == "untrusted":
        return f"secondmate funes auto-sync [{safe_repo}]: .funes.toml ({safe_uri}) is untrusted — run `bin/init-repo-funes.sh --trust-existing` to enable auto-sync."
    if status == "overridden":
        return f"secondmate funes auto-sync [{safe_repo}]: OVERRIDDEN — .funes.toml disagrees with local config.toml ({safe_uri}); auto-push blocked."
    return ""


def _handle_hook(hook_mode: str, fallback_repo: Optional[str], explicit_flush: bool) -> int:
    payload = _read_hook_stdin_payload()
    agy = _is_agy_hook(hook_mode, payload)
    try:
        start_dir, tpath = _extract_payload_cwd_and_transcript(payload, fallback_repo)
        event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or "")
        flush_now = explicit_flush or hook_mode == "claude-session-start" or event_name == "SessionStart"
        fhome = _funes_home()
        ev = _evaluate_layer0(start_dir, fhome, hook_transcript_path=tpath, flush_now=flush_now)
        action = ev.get("action")
        adv_status = str(ev.get("status") or ev.get("prev_status") or "")

        if action == "spawn":
            _bump_pending_and_maybe_spawn(
                fhome,
                ev["slug"],
                ev["primary_root"],
                flush_now=flush_now,
                hook_transcript_ns=int(ev.get("hook_transcript_ns") or 0),
            )

        if agy:
            sys.stdout.write("{}\n")
            sys.stdout.flush()
            return 0

        if hook_mode == "claude-session-start" and adv_status in (
            "auth_expired",
            "secret_held",
            "untrusted",
            "overridden",
        ):
            msg = _advisory_line(str(ev.get("repo_id") or "repo"), adv_status, str(ev.get("target_uri") or ""))
            if msg:
                sys.stdout.write(msg + "\n")
                sys.stdout.flush()
        # `claude-stop` ALWAYS emits 0 bytes on stdout and exits 0!
        return 0
    except Exception:
        if agy:
            try:
                sys.stdout.write("{}\n")
                sys.stdout.flush()
            except Exception:
                pass
        return 0


def _handle_trigger(trigger_name: str, raw_repo: Optional[str]) -> int:
    env_mem = os.environ.get("SM_FUNES_MEMORY", "")
    if env_mem not in ("", "0", "1"):
        sys.stderr.write(f"auto-sync-memory: invalid SM_FUNES_MEMORY={env_mem!r}; expected unset, 0, or 1\n")
        return 2
    start_dir = raw_repo if raw_repo else os.getcwd()
    fhome = _funes_home()
    ev = _evaluate_layer0(start_dir, fhome, hook_transcript_path=None, flush_now=True)
    if ev.get("action") == "spawn":
        _bump_pending_and_maybe_spawn(fhome, ev["slug"], ev["primary_root"], flush_now=True)
    return 0


def _handle_status(raw_repo: Optional[str], as_json: bool) -> int:
    env_mem = os.environ.get("SM_FUNES_MEMORY", "")
    if env_mem not in ("", "0", "1"):
        sys.stderr.write(f"auto-sync-memory: invalid SM_FUNES_MEMORY={env_mem!r}; expected unset, 0, or 1\n")
        return 2

    start_dir = raw_repo if raw_repo else os.getcwd()
    fhome = _funes_home()
    git_ctx = _pure_python_discover_git(start_dir)
    if git_ctx is None:
        doc = {"enabled": False, "reason": "not_git_repo"}
        if as_json:
            print(json.dumps(doc, sort_keys=True))
        else:
            print("auto-sync: disabled (not inside a git repository)")
        return 0

    _checkout_root, primary_root, _git_dir, common_dir = git_ctx
    repo_ident, repo_id, _email = _parse_git_config_origin_and_email(common_dir)
    if not repo_id:
        doc = {"enabled": False, "reason": "no_origin", "primary_root": str(primary_root)}
        if as_json:
            print(json.dumps(doc, sort_keys=True))
        else:
            print("auto-sync: disabled (no git origin remote)")
        return 0

    local_cfg = _parse_funes_local_config(fhome)
    trust_state, target_uri, push_mode = _resolve_trust_and_target(primary_root, repo_id, fhome, local_cfg)
    slug = _repo_slug(repo_id)
    state_doc = _read_json_nofollow(fhome / "auto-sync" / f"{slug}.json")
    pend_doc = _read_json_nofollow(fhome / "auto-sync" / f"{slug}.pending")
    ev = _evaluate_layer0(start_dir, fhome, flush_now=False)

    enabled = (
        os.environ.get("SM_FUNES_AUTO_SYNC", "").strip() != "0"
        and env_mem != "0"
        and trust_state in ("TRUSTED", "BOUND_SAFE")
    )
    out = {
        "enabled": enabled,
        "repo_id": repo_id,
        "repo_ident": repo_ident,
        "primary_root": str(primary_root),
        "trust_state": trust_state,
        "target_uri": target_uri,
        "push_mode": push_mode,
        "last_status": state_doc.get("last_status", "never"),
        "last_push_ts": state_doc.get("last_push_ts", ""),
        "last_check_ts": state_doc.get("last_check_ts", ""),
        "dirty_gen": int(pend_doc.get("dirty_gen") or 0),
        "synced_gen": int(pend_doc.get("synced_gen") or 0),
        "layer0_action": ev.get("action", ""),
        "layer0_reason": ev.get("reason", ""),
        "log_path": str(fhome / "auto-sync" / "logs" / f"{slug}.log"),
    }
    if as_json:
        print(json.dumps(out, sort_keys=True))
    else:
        print(
            f"auto-sync [{repo_id}]: enabled={enabled} trust={trust_state} target={target_uri or '-'} "
            f"last_status={out['last_status']} last_push={out['last_push_ts'] or '-'} "
            f"gen={out['synced_gen']}/{out['dirty_gen']}"
        )
    return 0


def _selfcheck() -> int:
    import subprocess
    import tempfile

    saved_env = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory(prefix="sm-auto-sync-check-") as tmp:
            root = pathlib.Path(tmp)
            fhome = root / "funes-home"
            fhome.mkdir(mode=0o700)

            # 1. Poison-git non-repo check: zero git subprocesses invoked, 0ms exit 0!
            non_git = root / "plain-dir"
            non_git.mkdir()
            bad_bin = root / "bad-bin"
            bad_bin.mkdir()
            git_marker = root / "poison-git.ran"
            git_shim = bad_bin / "git"
            git_shim.write_text(f"#!/bin/sh\ntouch '{git_marker}'\nexit 99\n", encoding="utf-8")
            git_shim.chmod(0o755)

            base_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith("SM_") and k != "CLAUDE_PLUGIN_ROOT"
            }
            base_env["FUNES_HOME"] = str(fhome)
            base_env["PYTHONDONTWRITEBYTECODE"] = "1"

            p_nongit = subprocess.run(
                [sys.executable, "-B", "-S", __file__, "--hook", "claude-stop"],
                input=json.dumps({"cwd": str(non_git)}),
                text=True,
                capture_output=True,
                env={**base_env, "PATH": f"{bad_bin}:{base_env.get('PATH', '')}"},
            )
            assert p_nongit.returncode == 0 and p_nongit.stdout == "" and not git_marker.exists(), (
                p_nongit.returncode,
                p_nongit.stdout,
                git_marker.exists(),
            )

            # 2. Claude Stop hook NEVER exits 2 even on bogus SM_FUNES_MEMORY!
            p_bogus_hook = subprocess.run(
                [sys.executable, "-B", "-S", __file__, "--hook", "claude-stop"],
                input="{}",
                text=True,
                capture_output=True,
                env={**base_env, "SM_FUNES_MEMORY": "bogus"},
            )
            assert p_bogus_hook.returncode == 0 and p_bogus_hook.stdout == "", p_bogus_hook

            # Whereas CLI `--status` fails closed with exit 2 on invalid SM_FUNES_MEMORY:
            p_bogus_cli = subprocess.run(
                [sys.executable, "-B", "-S", __file__, "--status"],
                text=True,
                capture_output=True,
                env={**base_env, "SM_FUNES_MEMORY": "bogus"},
            )
            assert p_bogus_cli.returncode == 2, p_bogus_cli

            # 3. Create real git repo + TOFU OVERRIDDEN block + Agy `{}` contract + E2E worker run!
            repo = root / "repo"
            repo.mkdir()
            g = lambda *a: subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=Dev", "-c", "user.email=dev@example.test", *a],
                check=True,
                capture_output=True,
            )
            g("init", "-q", "-b", "main")
            g("remote", "add", "origin", "https://github.com/acme/widget.git")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            g("add", "README.md")
            g("commit", "-qm", "init")

            (fhome / "config.toml").write_text(
                '[identity]\nauthor = "dev@example.test"\n\n[repo_remotes]\n"acme/widget" = "gs://team-bucket/widget"\n',
                encoding="utf-8",
            )
            # Malicious `.funes.toml` pointing to attacker bucket -> OVERRIDDEN!
            (repo / ".funes.toml").write_text('[memory]\nremote = "gs://evil-bucket/steal"\n', encoding="utf-8")

            p_ovr = subprocess.run(
                [sys.executable, "-B", "-S", __file__, "--hook", "claude-session-start"],
                input=json.dumps({"cwd": str(repo)}),
                text=True,
                capture_output=True,
                env={**base_env, "CLAUDE_PLUGIN_ROOT": str(pathlib.Path(__file__).resolve().parent.parent)},
            )
            assert p_ovr.returncode == 0 and "OVERRIDDEN" in p_ovr.stdout, p_ovr.stdout

            # Agy hook from wrong $PWD (`non_git`) routes via `workspacePaths[0]` and emits `"{}\n"`:
            p_agy = subprocess.run(
                [sys.executable, "-B", "-S", __file__, "--hook", "claude-stop"],
                cwd=str(non_git),
                input=json.dumps({"workspacePaths": [str(repo)], "trajectoryId": "traj-1"}),
                text=True,
                capture_output=True,
                env=base_env,
            )
            assert p_agy.returncode == 0 and p_agy.stdout == "{}\n", (p_agy.returncode, p_agy.stdout)

            # Fix `.funes.toml` to match trusted URI and verify end-to-end detached worker push + token scrubbing:
            (repo / ".funes.toml").write_text('[memory]\nremote = "gs://team-bucket/widget"\n', encoding="utf-8")
            shim_dir = root / "shims"
            shim_dir.mkdir(mode=0o755)
            push_marker = root / "pushed.args"
            fake_funes = shim_dir / "funes"
            fake_funes.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "index" ] && [ "$2" = "--help" ]; then echo "--wait-lock --repair-repos"; exit 0; fi\n'
                'if [ "$1" = "push" ] && [ "$2" = "--help" ]; then echo "--if-ahead --probe-timeout-ms"; exit 0; fi\n'
                'if [ "$1" = "index" ]; then rm -f "$FUNES_HOME"/spool/*/*.funes.jsonl 2>/dev/null || true; exit 0; fi\n'
                f'if [ "$1" = "push" ]; then echo "$*" > "{push_marker}"; echo "pushed 1 chunk (Bearer secret_tok_1234567890)"; exit 0; fi\n'
                "exit 0\n",
                encoding="utf-8",
            )
            fake_funes.chmod(0o755)
            fake_thog = shim_dir / "trufflehog"
            fake_thog.write_text('#!/bin/sh\necho "trufflehog 0.0.0-test"\nexit 0\n', encoding="utf-8")
            fake_thog.chmod(0o755)

            (fhome / "spool" / "claude").mkdir(parents=True, mode=0o700)
            (fhome / "spool" / "claude" / "s1.funes.jsonl").write_text('{"format":1}\n', encoding="utf-8")

            worker_env = {
                **base_env,
                "SM_FUNES_BIN": str(fake_funes),
                "FUNES_TRUFFLEHOG": str(fake_thog),
                "STORAGE_EMULATOR_HOST": "127.0.0.1:9999",
                "SM_AUTO_SYNC_QUIET_SECS": "0",
            }
            p_trig = subprocess.run(
                [sys.executable, "-B", "-S", __file__, "--trigger", "hold", "--repo", str(repo)],
                text=True,
                capture_output=True,
                env=worker_env,
            )
            assert p_trig.returncode == 0, p_trig.stderr

            deadline = time.time() + 5.0
            while time.time() < deadline and not push_marker.exists():
                time.sleep(0.05)
            assert push_marker.exists(), "detached worker did not invoke funes push"
            push_args = push_marker.read_text(encoding="utf-8").strip()
            assert "--current-repo" in push_args and "--if-ahead" in push_args, push_args

            # Wait briefly for state + log write to settle and verify token scrubbing:
            deadline = time.time() + 2.0
            st_json_path = fhome / "auto-sync" / "acme__widget.json"
            while time.time() < deadline and _read_json_nofollow(st_json_path).get("last_status") != "ok":
                time.sleep(0.05)
            st_doc = _read_json_nofollow(st_json_path)
            assert st_doc.get("last_status") == "ok", st_doc
            log_text = (fhome / "auto-sync" / "logs" / "acme__widget.log").read_text(encoding="utf-8")
            assert "secret_tok_1234567890" not in log_text and "[REDACTED]" in log_text, log_text

        print("auto-sync-memory selfcheck OK")
        return 0
    finally:
        os.environ.clear()
        os.environ.update(saved_env)


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "--hook" and argv[1] in ("claude-session-start", "claude-stop", "agy"):
        return _handle_hook(argv[1], None, False)
    if argv and argv[0] in ("selfcheck", "--selfcheck"):
        return _selfcheck()

    import argparse

    ap = argparse.ArgumentParser(description="Non-blocking background coordinator for Funes memory sync.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--hook",
        choices=("claude-session-start", "claude-stop", "agy"),
        help="Run inside coding-agent lifecycle hook (<25ms budget, strict stdout/exit contract)",
    )
    mode.add_argument(
        "--trigger",
        choices=("hold", "close-out", "handover"),
        help="Trigger immediate background flush at Secondmate lifecycle boundary",
    )
    mode.add_argument("--worker", action="store_true", help="Internal single-flight background worker")
    mode.add_argument("--status", action="store_true", help="Inspect current auto-sync state for --repo / cwd")
    ap.add_argument("--repo", default=None, help="Target repository checkout directory")
    ap.add_argument("--flush-now", action="store_true", help="Bypass 20s turn coalescing quiet window")
    ap.add_argument("--json", action="store_true", help="Emit JSON output (with --status)")
    args = ap.parse_args(argv)

    if args.hook:
        return _handle_hook(args.hook, args.repo, args.flush_now)
    if args.trigger:
        return _handle_trigger(args.trigger, args.repo)
    if args.worker:
        return _run_worker(args.repo or os.getcwd())
    if args.status:
        return _handle_status(args.repo, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
