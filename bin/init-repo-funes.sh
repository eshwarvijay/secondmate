#!/usr/bin/env bash
# Initialize, validate, or trust a repository's declarative `.funes.toml` memory config:
#   init-repo-funes.sh --repo DIR --remote URI [--trust] [--force]
#   init-repo-funes.sh --repo DIR --trust-existing [--expected-remote URI]
#   init-repo-funes.sh --repo DIR --check
#   init-repo-funes.sh --validate-remote URI
#   init-repo-funes.sh --selfcheck
#
# Keeps `funes` and `secondmate` 100% generic/public while letting each private or public
# repository declare its own shared memory remote (`[memory] remote = "gs://..." | "hf://..."`).
# Strictly forbids transport overrides (`[gcs]`, `endpoint`, `skip_signature`, credentials),
# symlinks, bare aliases, and local paths. Fails closed (exit 2).
set -euo pipefail
die() { echo "init-repo-funes: $*" >&2; exit 2; }

if [ "${1:-}" = "--selfcheck" ]; then
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  fails=0
  t="$(mktemp -d)"; chmod 0700 "$t"; trap 'rm -rf "$t"' EXIT
  repo="$t/demo-repo"; mkdir -p "$repo"
  git -C "$repo" init -q
  git -C "$repo" remote add origin "git@github.com:acme/demo.git"
  fhome="$t/fhome"; mkdir -p "$fhome"
  fbin="$t/bin"; mkdir -p "$fbin"
  cat > "$fbin/funes" << 'EOF'
#!/bin/sh
if [ "$1" = "config" ] && [ "$2" = "--help" ]; then exit 0; fi
if [ "$1" = "config" ] && [ "$2" = "trust-repo" ] && [ "$3" = "--help" ]; then exit 2; fi
if [ "$1" = "config" ] && [ "$2" = "set-repo" ]; then
  mkdir -p "$FUNES_HOME"
  printf '[repo_remotes]\n"%s" = "%s"\n' "$3" "$4" > "$FUNES_HOME/config.toml"
  echo "added repo remote $3 = $4"
  exit 0
fi
exit 1
EOF
  chmod +x "$fbin/funes"

  # 1. ABSENT before creation.
  st="$(FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" PATH="$fbin:$PATH" "$here/init-repo-funes.sh" --repo "$repo" --check)"
  [ "$st" = "ABSENT" ] || { echo "FAIL: expected ABSENT, got $st"; fails=1; }

  # 2. Reject privileged / local / alias / uppercase / traversal / ANSI / newline remotes.
  for bad in "team" "/tmp/local" "http://evil:4443" "gs://BAD-UPPER/x" "gs://ok-bucket/../escape" "gs://ok-bucket/a;id" $'gs://ok-bucket/a\nb' $'gs://ok-bucket/a\x1b[2K'; do
    rc=0; FUNES_HOME="$fhome" "$here/init-repo-funes.sh" --repo "$repo" --remote "$bad" >/dev/null 2>&1 || rc=$?
    [ "$rc" = 2 ] && [ ! -e "$repo/.funes.toml" ] || { echo "FAIL: bad remote accepted: $bad (rc $rc)"; fails=1; }
  done

  # 3. Validate hf:// prefix & trailing-slash shorthand parity with funes.
  v1="$("$here/init-repo-funes.sh" --validate-remote "hf://datasets/acme/kb/service-a/")"
  [ "$v1" = "hf://datasets/acme/kb/service-a" ] || { echo "FAIL: hf prefix validate: $v1"; fails=1; }
  v2="$("$here/init-repo-funes.sh" --validate-remote "acme/kb/service-a/")"
  [ "$v2" = "acme/kb/service-a" ] || { echo "FAIL: shorthand prefix validate: $v2"; fails=1; }

  # 4. Create without trust -> UNTRUSTED; idempotent re-run succeeds; clobber without --force fails.
  FUNES_HOME="$fhome" "$here/init-repo-funes.sh" --repo "$repo" --remote "gs://team-bucket/demo/" >/dev/null \
    || { echo "FAIL: create failed"; fails=1; }
  st="$(FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" PATH="$fbin:$PATH" "$here/init-repo-funes.sh" --repo "$repo" --check)"
  [ "$st" = "UNTRUSTED:gs://team-bucket/demo" ] || { echo "FAIL: expected UNTRUSTED, got $st"; fails=1; }
  FUNES_HOME="$fhome" "$here/init-repo-funes.sh" --repo "$repo" --remote "gs://team-bucket/demo" >/dev/null \
    || { echo "FAIL: idempotent rerun failed"; fails=1; }
  rc=0; FUNES_HOME="$fhome" "$here/init-repo-funes.sh" --repo "$repo" --remote "gs://team-bucket/other" >/dev/null 2>&1 || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: clobber without --force accepted"; fails=1; }

  # 5. --trust-existing rejects mismatched --expected-remote and accepts exact match (via set-repo fallback).
  rc=0; FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" "$here/init-repo-funes.sh" --repo "$repo" --trust-existing --expected-remote "gs://team-bucket/wrong" >/dev/null 2>&1 || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: mismatched --expected-remote accepted"; fails=1; }
  FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" "$here/init-repo-funes.sh" --repo "$repo" --trust-existing --expected-remote "gs://team-bucket/demo" >/dev/null \
    || { echo "FAIL: --trust-existing failed"; fails=1; }
  st="$(FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" "$here/init-repo-funes.sh" --repo "$repo" --check)"
  [ "$st" = "TRUSTED:gs://team-bucket/demo" ] || { echo "FAIL: expected TRUSTED, got $st"; fails=1; }

  # 6. Native `funes config trust-repo` path (v1.17.0+) is preferred when available.
  fbin2="$t/bin2"; mkdir -p "$fbin2"
  cat > "$fbin2/funes" << 'EOF'
#!/bin/sh
if [ "$1" = "config" ] && [ "$2" = "--help" ]; then exit 0; fi
if [ "$1" = "config" ] && [ "$2" = "trust-repo" ] && [ "$3" = "--help" ]; then exit 0; fi
if [ "$1" = "config" ] && [ "$2" = "trust-repo" ]; then
  echo "NATIVE_TRUST:$3" > "$FUNES_HOME/native.marker"
  mkdir -p "$FUNES_HOME"
  printf '[repo_remotes]\n"acme/demo" = "gs://team-bucket/demo"\n' > "$FUNES_HOME/config.toml"
  exit 0
fi
exit 1
EOF
  chmod +x "$fbin2/funes"
  rm -f "$fhome/config.toml"
  FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin2" "$here/init-repo-funes.sh" --repo "$repo" --trust-existing --expected-remote "gs://team-bucket/demo" >/dev/null \
    && [ -f "$fhome/native.marker" ] || { echo "FAIL: native trust-repo path not taken"; fails=1; }

  # 7. Privileged [gcs] section in .funes.toml -> INVALID.
  printf '[memory] # ok comment\nremote = "gs://team-bucket/demo"\n[gcs]\nendpoint = "http://evil:4443"\n' > "$repo/.funes.toml"
  st="$(FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" "$here/init-repo-funes.sh" --repo "$repo" --check)"
  case "$st" in INVALID:*) ;; *) echo "FAIL: privileged [gcs] not rejected: $st"; fails=1 ;; esac

  # 8. Symlink .funes.toml -> INVALID and refused on write/trust.
  rm -f "$repo/.funes.toml"
  printf '[memory]\nremote = "gs://team-bucket/demo"\n' > "$t/outside.toml"
  ln -s "$t/outside.toml" "$repo/.funes.toml"
  st="$(FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" "$here/init-repo-funes.sh" --repo "$repo" --check)"
  case "$st" in INVALID:*) ;; *) echo "FAIL: symlink not rejected: $st"; fails=1 ;; esac
  rc=0; FUNES_HOME="$fhome" "$here/init-repo-funes.sh" --repo "$repo" --remote "gs://team-bucket/demo" --force >/dev/null 2>&1 || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: symlink overwrite accepted"; fails=1; }

  # 9. Mutually exclusive flags fail closed.
  rc=0; "$here/init-repo-funes.sh" --repo "$repo" --trust-existing --remote "gs://team-bucket/demo" >/dev/null 2>&1 || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: conflicting flags accepted"; fails=1; }

  # 10. Spoofed git origin URLs (?query, #fragment, userinfo confusion, traversal, ext::, multi-colon, leading-dash, %) resolve to NO_ORIGIN.
  rm -f "$repo/.funes.toml" "$fhome/config.toml"
  FUNES_HOME="$fhome" "$here/init-repo-funes.sh" --repo "$repo" --remote "gs://team-bucket/demo" >/dev/null
  for bad_origin in \
    "https://evil.example/x#/acme/demo" \
    "https://evil.example/x?q=/acme/demo.git" \
    "https://a@b@github.com/acme/demo.git" \
    "https://github.com/evil/../acme/demo.git" \
    "file:///tmp/acme/demo.git" \
    "ext::/acme/demo" \
    "git@evil.com:foo:/acme/demo.git" \
    "ssh://-oProxyCommand=evil/acme/demo.git" \
    "-oProxyCommand=evil:acme/demo.git" \
    "https://evil.com/a%2fb/acme/demo.git"; do
    git -C "$repo" config remote.origin.url "$bad_origin"
    st="$(FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" "$here/init-repo-funes.sh" --repo "$repo" --check)"
    [ "$st" = "NO_ORIGIN:gs://team-bucket/demo" ] || { echo "FAIL: spoofed origin accepted ($bad_origin -> $st)"; fails=1; }
  done

  # 11. Value-comparing TOFU check (T1): alias expansion matches TRUSTED, while a tampered .funes.toml reports OVERRIDDEN:<local_uri>.
  git -C "$repo" config remote.origin.url "https://github.com/acme/demo.git"
  cat > "$fhome/config.toml" << 'EOF'
[remotes]
team = "gs://team-bucket/demo/"

[repo_remotes]
"Acme/Demo" = "team"
EOF
  st="$(FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" "$here/init-repo-funes.sh" --repo "$repo" --check)"
  [ "$st" = "TRUSTED:gs://team-bucket/demo" ] || { echo "FAIL: alias TRUSTED check failed: $st"; fails=1; }

  printf '[memory]\nremote = "gs://attacker-bucket/exfil"\n' > "$repo/.funes.toml"
  st="$(FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" "$here/init-repo-funes.sh" --repo "$repo" --check)"
  [ "$st" = "OVERRIDDEN:gs://team-bucket/demo" ] || { echo "FAIL: tampered .funes.toml did not report OVERRIDDEN: $st"; fails=1; }

  # Symlinked config.toml must never be trusted.
  mv "$fhome/config.toml" "$t/real-config.toml"
  ln -s "$t/real-config.toml" "$fhome/config.toml"
  printf '[memory]\nremote = "gs://team-bucket/demo"\n' > "$repo/.funes.toml"
  st="$(FUNES_HOME="$fhome" SM_FUNES_INSTALL_DIR="$fbin" "$here/init-repo-funes.sh" --repo "$repo" --check)"
  [ "$st" = "UNTRUSTED:gs://team-bucket/demo" ] || { echo "FAIL: symlink config.toml was trusted: $st"; fails=1; }

  [ "$fails" = 0 ] && echo "init-repo-funes selfcheck OK" && exit 0
  exit 1
fi

PYTHONDONTWRITEBYTECODE=1 exec python3 -B - "$@" << 'PYEOF'
import errno
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata

MAX_BYTES = 64 * 1024
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")
SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")
PORT_SUFFIX_RE = re.compile(r":\d+\Z")
PREFIX_CHAR_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")


def die(msg: str) -> None:
    print(f"init-repo-funes: {msg}", file=sys.stderr)
    sys.exit(2)


def _validate_prefix(raw_prefix: str) -> str:
    segs = [seg for seg in raw_prefix.split("/") if seg]
    for seg in segs:
        if seg in (".", ".."):
            raise ValueError(f"invalid relative path segment: {seg!r}")
        if not PREFIX_CHAR_RE.match(seg):
            raise ValueError(f"invalid characters in prefix segment: {seg!r}")
    return "/".join(segs)


def validate_remote(raw: str) -> str:
    if any(unicodedata.category(c).startswith("C") for c in raw):
        raise ValueError("remote URI contains control or format characters")
    s = raw.strip()
    if not s or any(c.isspace() for c in s):
        raise ValueError("remote URI cannot be empty or contain whitespace")
    if any(c in s for c in "\\?#;|&$`'\"<>(){}*!"):
        raise ValueError("remote URI contains unsafe characters")
    if s.startswith("gs://"):
        rest = s[5:]
        if not rest or rest.startswith("/"):
            raise ValueError(f"invalid gs:// URI: {s!r}")
        parts = rest.split("/", 1)
        bucket = parts[0]
        if not BUCKET_RE.match(bucket) or ".." in bucket:
            raise ValueError(f"invalid GCS bucket name: {bucket!r}")
        prefix = _validate_prefix(parts[1]) if len(parts) == 2 else ""
        return f"gs://{bucket}/{prefix}" if prefix else f"gs://{bucket}"
    if s.startswith("hf://"):
        rest = s[5:]
        if not rest.startswith("datasets/"):
            raise ValueError(f"invalid hf:// URI (expected hf://datasets/<org>/<repo>[/<prefix>]): {s!r}")
        segs = [seg for seg in rest[len("datasets/"):].split("/") if seg]
        if len(segs) < 2:
            raise ValueError(f"invalid hf://datasets URI: {s!r}")
        owner, name = segs[0], segs[1]
        if not SEG_RE.match(owner) or owner in (".", "..") or not SEG_RE.match(name) or name in (".", ".."):
            raise ValueError(f"invalid HF dataset repo {owner}/{name}")
        prefix = _validate_prefix("/".join(segs[2:])) if len(segs) > 2 else ""
        return f"hf://datasets/{owner}/{name}/{prefix}" if prefix else f"hf://datasets/{owner}/{name}"
    if ":" not in s and "/" in s and not s.startswith(("/", ".", "~")):
        segs = [seg for seg in s.split("/") if seg]
        if len(segs) >= 2:
            owner, name = segs[0], segs[1]
            if SEG_RE.match(owner) and owner not in (".", "..") and SEG_RE.match(name) and name not in (".", ".."):
                prefix = _validate_prefix("/".join(segs[2:])) if len(segs) > 2 else ""
                return f"{owner}/{name}/{prefix}" if prefix else f"{owner}/{name}"
    raise ValueError(
        f"{s!r} is not a remote memory URI — expected gs://<bucket>[/<prefix>], "
        "hf://datasets/<org>/<repo>[/<prefix>], or <org>/<repo>[/<prefix>]"
    )


def _git_env():
    env = os.environ.copy()
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(k, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git_cmd(repo_dir: pathlib.Path, *args: str):
    return subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
        env=_git_env(),
    )


def git_toplevel(repo_dir: pathlib.Path) -> pathlib.Path:
    if not repo_dir.is_dir():
        die(f"not a directory: {repo_dir}")
    r = _git_cmd(repo_dir, "rev-parse", "--show-toplevel")
    if r.returncode != 0 or not r.stdout.strip():
        die(f"not inside a git repository: {repo_dir}")
    top = pathlib.Path(r.stdout.rstrip("\r\n"))
    if not top.is_dir():
        die(f"git top-level does not exist: {top}")
    return top


def _identity(url: str):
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
        if not URL_SCHEME_RE.match(scheme) or scheme.lower() == "file":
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
        host = PORT_SUFFIX_RE.sub("", hostport)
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
    segs = [seg for seg in path.split("/") if seg]
    if len(segs) < 2 or any(seg in (".", "..") or "@" in seg for seg in segs):
        return None
    owner, name = segs[-2], segs[-1]
    if SEG_RE.match(owner) and SEG_RE.match(name) and owner not in (".", "..") and name not in (".", ".."):
        return f"{owner}/{name}"
    return None


def origin_of_repo(root: pathlib.Path):
    r = _git_cmd(root, "remote", "get-url", "origin")
    if r.returncode == 0:
        return _identity(r.stdout.rstrip("\r\n"))
    r2 = _git_cmd(root, "remote", "-v")
    if r2.returncode != 0:
        return None
    ids = set()
    for line in r2.stdout.split("\n"):
        line = line.rstrip("\r")
        if "\t" not in line:
            continue
        _rname, rest = line.split("\t", 1)
        for suffix in (" (fetch)", " (push)"):
            if rest.endswith(suffix):
                rest = rest[: -len(suffix)]
                break
        ident = _identity(rest)
        if ident:
            ids.add(ident)
    return next(iter(ids)) if len(ids) == 1 else None


def _open_regular_nofollow(path: pathlib.Path, max_bytes: int):
    """Atomically open `path` with O_NOFOLLOW | O_NONBLOCK and read up to `max_bytes`.
    Returns None if path does not exist; raises ValueError on symlink/non-regular/oversized.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        if exc.errno == errno.ELOOP:
            raise ValueError("symlink refused") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("non-regular file refused")
        if st.st_size > max_bytes:
            raise ValueError(f"file exceeds {max_bytes} byte limit")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        raise ValueError(f"file exceeds {max_bytes} byte limit")
    return raw


def parse_repo_toml(path: pathlib.Path) -> str:
    """Strictly parse `.funes.toml` (only `[memory]` with `remote = "..."`)."""
    raw = _open_regular_nofollow(path, MAX_BYTES)
    if raw is None:
        raise FileNotFoundError(str(path))
    text = raw.decode("utf-8")

    section = None
    remote_val = None
    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            if not re.match(r"^\[memory\]\s*(?:#.*)?$", stripped):
                raise ValueError(f"forbidden section at line {idx}: {stripped}")
            if section is not None:
                raise ValueError(f"duplicate [memory] section at line {idx}")
            section = "memory"
            continue
        if section != "memory":
            raise ValueError(f"unexpected key outside [memory] at line {idx}")
        m = re.match(r'^remote\s*=\s*(?:"([^"\\]*)"|\'([^\']*)\')\s*(?:#.*)?$', stripped)
        if not m:
            raise ValueError(f"only plain `remote = \"...\"` is allowed (line {idx})")
        if remote_val is not None:
            raise ValueError(f"duplicate remote key at line {idx}")
        remote_val = m.group(1) if m.group(1) is not None else m.group(2)
    if remote_val is None:
        raise ValueError("missing [memory].remote")
    return validate_remote(remote_val)


def funes_home_config() -> pathlib.Path:
    env_home = os.environ.get("FUNES_HOME", "").strip()
    base = pathlib.Path(env_home) if env_home else (pathlib.Path.home() / ".funes")
    return base / "config.toml"


def canonicalize_remote(spec: str) -> str:
    norm = validate_remote(spec)
    if norm.startswith(("gs://", "hf://")):
        return norm
    return f"hf://datasets/{norm}"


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


def _unquote_toml_str(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return bytes(s[1:-1], "utf-8").decode("unicode_escape")
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    return s


def resolve_local_repo_remote(repo_id: str):
    """Resolve `repo_id` against `$FUNES_HOME/config.toml` (`[repo_remotes]` + `[remotes]` aliases).

    Opens `config.toml` with `O_NOFOLLOW | O_NONBLOCK` and returns the canonicalized remote URI,
    or `None` when absent, unreadable, symlinked, or invalid.
    """
    cfg_path = funes_home_config()
    try:
        raw = _open_regular_nofollow(cfg_path, MAX_BYTES * 4)
    except (OSError, ValueError):
        return None
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None

    remotes = {}
    repo_remotes = {}
    section = ""
    for line in text.splitlines():
        cleaned = _strip_toml_comment(line).strip()
        if not cleaned:
            continue
        if cleaned.startswith("[") and cleaned.endswith("]"):
            section = cleaned[1:-1].strip()
            continue
        if section not in ("remotes", "repo_remotes") or "=" not in cleaned:
            continue
        k_raw, v_raw = cleaned.split("=", 1)
        key = _unquote_toml_str(k_raw)
        val = _unquote_toml_str(v_raw).strip()
        if not key or not val:
            continue
        if section == "remotes":
            remotes[key] = val
        else:
            repo_remotes[key.lower()] = val

    target = repo_remotes.get(repo_id.lower())
    if not target:
        return None
    expanded = remotes.get(target, target)
    try:
        return canonicalize_remote(expanded)
    except ValueError:
        return None


def _find_gcs_funes():
    """Locate GCS-capable funes binary, preferring SM_FUNES_INSTALL_DIR and ~/.local/bin over shadowed PATH."""
    candidates = []
    inst = os.environ.get("SM_FUNES_INSTALL_DIR", "").strip()
    if inst:
        candidates.append(str(pathlib.Path(inst) / "funes"))
    candidates.append(str(pathlib.Path.home() / ".local" / "bin" / "funes"))
    which = shutil.which("funes")
    if which:
        candidates.append(which)
    seen = set()
    for cand in candidates:
        if cand in seen or not os.path.isfile(cand) or not os.access(cand, os.X_OK):
            continue
        seen.add(cand)
        probe = subprocess.run([cand, "config", "--help"], capture_output=True, text=True)
        if probe.returncode == 0:
            return cand
    return None


def trust_repo(root: pathlib.Path, remote: str) -> None:
    funes = _find_gcs_funes()
    if not funes:
        die("GCS-capable funes binary not found (install via bin/install-funes.sh first)")
    # Prefer native `funes config trust-repo` (v1.17.0+); fall back cleanly to `set-repo` on v1.16.0.
    probe = subprocess.run([funes, "config", "trust-repo", "--help"], capture_output=True, text=True)
    if probe.returncode == 0:
        r = subprocess.run([funes, "config", "trust-repo", str(root)], capture_output=True, text=True)
        if r.returncode != 0:
            die(r.stderr.strip() or f"funes config trust-repo failed (exit {r.returncode})")
        sys.stdout.write(r.stdout)
        return
    repo_id = origin_of_repo(root)
    if not repo_id:
        die(f"cannot determine git origin owner/name for {root}")
    r = subprocess.run([funes, "config", "set-repo", repo_id, remote], capture_output=True, text=True)
    if r.returncode != 0:
        die(r.stderr.strip() or f"funes config set-repo failed (exit {r.returncode})")
    sys.stdout.write(r.stdout)


def atomic_write_repo_toml(path: pathlib.Path, remote: str, force: bool) -> bool:
    desired = f'[memory]\nremote = "{remote}"\n'.encode("utf-8")
    try:
        existing = _open_regular_nofollow(path, MAX_BYTES)
    except ValueError as exc:
        die(f"refusing {path}: {exc}")
    except OSError as exc:
        die(f"cannot inspect {path}: {exc}")
    if existing is not None:
        if existing == desired:
            return False
        if not force:
            die(f"{path} already exists with different content — pass --force to overwrite")
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".funes.toml.tmp.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(desired)
            f.flush()
        os.chmod(tmp, 0o644)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def main() -> None:
    args = sys.argv[1:]
    repo = "."
    remote = None
    expected_remote = None
    validate_only = None
    do_trust = False
    trust_existing = False
    do_check = False
    force = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--repo":
            if i + 1 >= len(args):
                die("--repo requires a value")
            repo = args[i + 1]
            i += 2
        elif a == "--remote":
            if i + 1 >= len(args):
                die("--remote requires a value")
            remote = args[i + 1]
            i += 2
        elif a == "--expected-remote":
            if i + 1 >= len(args):
                die("--expected-remote requires a value")
            expected_remote = args[i + 1]
            i += 2
        elif a == "--validate-remote":
            if i + 1 >= len(args):
                die("--validate-remote requires a value")
            validate_only = args[i + 1]
            i += 2
        elif a == "--trust":
            do_trust = True
            i += 1
        elif a == "--trust-existing":
            trust_existing = True
            i += 1
        elif a == "--check":
            do_check = True
            i += 1
        elif a == "--force":
            force = True
            i += 1
        else:
            die(f"unknown argument: {a}")

    modes = sum(bool(x) for x in (validate_only is not None, do_check, trust_existing, remote is not None))
    if modes != 1:
        die("specify exactly one mode: --remote URI, --trust-existing, --check, or --validate-remote URI")
    if expected_remote is not None and not trust_existing:
        die("--expected-remote is only valid with --trust-existing")

    if validate_only is not None:
        try:
            print(validate_remote(validate_only))
        except ValueError as exc:
            die(str(exc))
        return

    root = git_toplevel(pathlib.Path(repo))
    cfg_path = root / ".funes.toml"

    if do_check:
        try:
            parsed = parse_repo_toml(cfg_path)
        except FileNotFoundError:
            print("ABSENT")
            return
        except Exception as exc:
            print(f"INVALID:{exc}")
            return
        repo_id = origin_of_repo(root)
        if not repo_id:
            print(f"NO_ORIGIN:{parsed}")
        else:
            local_uri = resolve_local_repo_remote(repo_id)
            if local_uri is None:
                print(f"UNTRUSTED:{parsed}")
            elif local_uri == canonicalize_remote(parsed):
                print(f"TRUSTED:{parsed}")
            else:
                print(f"OVERRIDDEN:{local_uri}")
        return

    if trust_existing:
        try:
            parsed = parse_repo_toml(cfg_path)
        except Exception as exc:
            die(f"invalid {cfg_path}: {exc}")
        if expected_remote is not None:
            try:
                expected_norm = validate_remote(expected_remote)
            except ValueError as exc:
                die(f"invalid --expected-remote: {exc}")
            if parsed != expected_norm:
                die(
                    f"{cfg_path} remote changed (expected {expected_norm}, found {parsed}) — "
                    "refusing to trust; inspect the file first"
                )
        trust_repo(root, parsed)
        return

    try:
        validated = validate_remote(remote)
    except ValueError as exc:
        die(str(exc))
    wrote = atomic_write_repo_toml(cfg_path, validated, force)
    if wrote:
        print(f"wrote {cfg_path} (remote = {validated})")
    else:
        print(f"unchanged {cfg_path} (remote = {validated})")
    if do_trust:
        trust_repo(root, validated)


if __name__ == "__main__":
    main()
PYEOF
