#!/usr/bin/env bash
# sync-memory.sh -- opt-in helper to convert Secondmate audit/ records, index audit + preserved
# worktree traces + coding-agent spools locally in funes, push the current repository's traces
# to its per-repo remote (e.g., GCS), and print a Sync & Attribution Receipt.
#
# Opt-in / Auto-enabled: runs automatically when the target repo is trusted in
# $FUNES_HOME/config.toml [repo_remotes] (and SM_FUNES_MEMORY != 0), or when SM_FUNES_MEMORY=1 / --force.
# Invalid SM_FUNES_MEMORY values fail closed (exit 2).
#
# Usage:
#   bin/sync-memory.sh [--repo DIR] [--source git|worktree] [--ref REF]
#                      [--local-only] [--audit-only] [--yes] [--force]
#   bin/sync-memory.sh --status [--repo DIR] [--json]
set -euo pipefail
die() { echo "sync-memory: $*" >&2; exit "${2:-1}"; }

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="." source="git" ref="HEAD" local_only=0 audit_only=0 yes_flag=0 force=0 status_mode=0 json_flag=0

while [ $# -gt 0 ]; do
  case "$1" in
    --repo)       [ $# -ge 2 ] || die "--repo requires a value" 2; repo="$2"; shift 2 ;;
    --source)     [ $# -ge 2 ] || die "--source requires a value" 2; source="$2"; shift 2 ;;
    --ref)        [ $# -ge 2 ] || die "--ref requires a value" 2; ref="$2"; shift 2 ;;
    --local-only) local_only=1; shift ;;
    --audit-only) audit_only=1; shift ;;
    --yes)        yes_flag=1; shift ;;
    --force)      force=1; shift ;;
    --status)     status_mode=1; shift ;;
    --json)       json_flag=1; shift ;;
    -h|--help)
      echo "usage: sync-memory.sh [--repo DIR] [--source git|worktree] [--ref REF] [--local-only] [--audit-only] [--yes] [--force] [--status [--json]]"
      exit 0 ;;
    *) die "unknown argument: $1" 2 ;;
  esac
done

if [ "$status_mode" -eq 1 ]; then
  st_args=(--status --repo "$repo")
  [ "$json_flag" -eq 1 ] && st_args+=(--json)
  exec python3 -B -S "$script_dir/auto-sync-memory.py" "${st_args[@]}"
fi

case "${SM_FUNES_MEMORY:-}" in
  0)
    if [ "$force" -ne 1 ]; then
      echo "sync-memory: SM_FUNES_MEMORY is not enabled (set SM_FUNES_MEMORY=1 or pass --force); skipping." >&2
      exit 0
    fi ;;
  "")
    if [ "$force" -ne 1 ]; then
      auto_trusted="$(PYTHONDONTWRITEBYTECODE=1 python3 -B -S "$script_dir/auto-sync-memory.py" --status --repo "$repo" --json 2>/dev/null \
        | PYTHONDONTWRITEBYTECODE=1 python3 -B -c 'import json,sys
try:
    d=json.load(sys.stdin)
    print("1" if d.get("trust_state") in ("TRUSTED","BOUND_SAFE") else "0")
except Exception:
    print("0")' 2>/dev/null || echo "0")"
      if [ "$auto_trusted" != "1" ]; then
        echo "sync-memory: SM_FUNES_MEMORY is not enabled (set SM_FUNES_MEMORY=1 or pass --force); skipping." >&2
        exit 0
      fi
    fi ;;
  1) ;;
  *) die "invalid SM_FUNES_MEMORY='${SM_FUNES_MEMORY}' (expected unset, 0, or 1)" 2 ;;
esac

retry_delay="${SM_SYNC_RETRY_DELAY:-1}"
[[ "$retry_delay" =~ ^[0-9]+([.][0-9]+)?$ ]] \
  || die "invalid SM_SYNC_RETRY_DELAY='${retry_delay}' (expected non-negative seconds)" 2

command -v funes >/dev/null 2>&1 || die "funes not found on PATH (run SM_FUNES_MEMORY=1 bin/doctor.sh --heal)"
config_help=""
config_help="$(funes config --help 2>/dev/null)" || die "installed funes lacks GCS/config support (run SM_FUNES_MEMORY=1 bin/doctor.sh --heal)"

_git_clean() {
  env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE GIT_TERMINAL_PROMPT=0 \
    git -c core.fsmonitor=false -c core.hooksPath=/dev/null "$@"
}

has_funes_jsonl() {
  local d="$1" f
  [ -d "$d" ] && [ ! -L "$d" ] || return 1
  for f in "$d"/*.funes.jsonl; do
    [ -f "$f" ] && [ ! -L "$f" ] && return 0
  done
  return 1
}

run_funes_index() {
  local attempt=0 rc=0
  while true; do
    rc=0
    funes "$@" </dev/null || rc=$?
    if [ "$rc" -ne 75 ]; then
      return "$rc"
    fi
    attempt=$((attempt + 1))
    if [ "$attempt" -gt 3 ]; then
      echo "sync-memory: warning: 'funes $*' stayed busy (EX_TEMPFAIL=75) after 3 retries" >&2
      return 75
    fi
    echo "sync-memory: funes store busy (exit 75); retrying in ${retry_delay}s (${attempt}/3)..." >&2
    sleep "$retry_delay"
  done
}

# Stage generated .funes.jsonl inside <git-common-dir>/secondmate-funes-{audit,traces}/
# so target repositories without .secondmate/ gitignored remain 100% clean for merge-sequencer.sh.
common_dir="$(_git_clean -C "$repo" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
traces_dir=""
audit_args=(--repo "$repo" --source "$source" --ref "$ref" --json)
if [ -n "$common_dir" ] && [ -d "$common_dir" ]; then
  audit_args+=(--out "$common_dir/secondmate-funes-audit")
  traces_dir="$common_dir/secondmate-funes-traces"
fi

summary="$(PYTHONDONTWRITEBYTECODE=1 python3 -B "$script_dir/audit-to-funes.py" "${audit_args[@]}")"
out_dir="$(printf '%s' "$summary" | PYTHONDONTWRITEBYTECODE=1 python3 -B -c 'import json,sys; print(json.load(sys.stdin)["out_dir"])')"
files="$(printf '%s' "$summary" | PYTHONDONTWRITEBYTECODE=1 python3 -B -c 'import json,sys; print(json.load(sys.stdin)["files"])')"
repo_id="$(printf '%s' "$summary" | PYTHONDONTWRITEBYTECODE=1 python3 -B -c 'import json,sys; print(json.load(sys.stdin)["repo_id"])')"
repo_ident="$(printf '%s' "$summary" | PYTHONDONTWRITEBYTECODE=1 python3 -B -c 'import json,sys; print(json.load(sys.stdin).get("repo_ident",""))')"
echo "sync-memory: converted $files audit file(s) -> $out_dir"

# 1. Index converted Secondmate audit/ artifacts.
store_busy=0
if [ "$files" -gt 0 ]; then
  idx_args=(index "$out_dir")
  [ "$yes_flag" -eq 1 ] && idx_args+=(--yes)
  idx_rc=0
  run_funes_index "${idx_args[@]}" || idx_rc=$?
  if [ "$idx_rc" -eq 75 ]; then
    store_busy=1
  elif [ "$idx_rc" -ne 0 ]; then
    exit "$idx_rc"
  fi
fi

# 2. Harvest live linked worktrees (--keep-live-cwd) and index unindexed preserved traces.
fhome="${FUNES_HOME:-$HOME/.funes}"
if [ "$audit_only" -eq 0 ] && [ -n "$common_dir" ] && [ -d "$common_dir" ]; then
  primary_for_wt="$(_git_clean -C "$repo" rev-parse --show-toplevel 2>/dev/null || true)"
  if [ "$(basename "$common_dir")" = ".git" ] && [ -d "$(dirname "$common_dir")" ]; then
    primary_for_wt="$(dirname "$common_dir")"
  fi
  if [ -n "$primary_for_wt" ] && [ -d "$primary_for_wt" ]; then
    while IFS= read -r -d '' wt_rec; do
      case "$wt_rec" in
        "worktree "*)
          wt_cand="${wt_rec#worktree }"
          if [ -d "$wt_cand" ] && [ "$wt_cand" != "$primary_for_wt" ]; then
            PYTHONDONTWRITEBYTECODE=1 python3 -B -S "$script_dir/preserve-worktree-traces.py" \
              --repo "$primary_for_wt" --worktree "$wt_cand" --funes-home "$fhome" \
              --keep-live-cwd --force --json >/dev/null 2>&1 || true
          fi ;;
      esac
    done < <(_git_clean -C "$primary_for_wt" worktree list --porcelain -z 2>/dev/null || true)
  fi
fi

has_unindexed_traces() {
  local d="$1" fh="$2"
  has_funes_jsonl "$d" || return 1
  SM_TDIR="$d" SM_FHOME="$fh" PYTHONDONTWRITEBYTECODE=1 python3 -B -c '
import json, os, pathlib, sys
tdir = pathlib.Path(os.environ["SM_TDIR"])
sfile = pathlib.Path(os.environ["SM_FHOME"]) / "state.json"
sources = {}
if sfile.is_file() and not sfile.is_symlink():
    try:
        doc = json.loads(sfile.read_text(encoding="utf-8", errors="replace"))
        if isinstance(doc, dict) and isinstance(doc.get("sources"), dict):
            sources = doc["sources"]
    except Exception:
        pass
for ent in os.scandir(str(tdir)):
    if not ent.name.endswith(".funes.jsonl") or ent.is_symlink() or not ent.is_file(follow_symlinks=False):
        continue
    st = ent.stat(follow_symlinks=False)
    sig = f"{st.st_size}:{st.st_mtime_ns // 1_000_000_000}.{st.st_mtime_ns % 1_000_000_000:09d}:{st.st_ino}"
    rec = sources.get(os.path.realpath(ent.path)) or sources.get(ent.path)
    if not isinstance(rec, dict) or rec.get("file_sig") != sig or str(rec.get("level") or "") not in ("ToolResult", "tool_result"):
        sys.exit(0)
sys.exit(1)
' 2>/dev/null
}

if [ -n "$traces_dir" ] && has_unindexed_traces "$traces_dir" "$fhome"; then
  t_args=(index "$traces_dir")
  [ "$yes_flag" -eq 1 ] && t_args+=(--yes)
  t_rc=0
  run_funes_index "${t_args[@]}" || t_rc=$?
  if [ "$t_rc" -eq 75 ]; then
    store_busy=1
  elif [ "$t_rc" -ne 0 ]; then
    exit "$t_rc"
  fi
fi

# 3. Drain non-empty coding-agent spools unless --audit-only.
if [ "$audit_only" -eq 0 ]; then
  for h_id in claude pi agy; do
    if has_funes_jsonl "$fhome/spool/$h_id"; then
      s_args=(index --harness "$h_id")
      [ "$yes_flag" -eq 1 ] && s_args+=(--yes)
      s_rc=0
      run_funes_index "${s_args[@]}" || s_rc=$?
      if [ "$s_rc" -eq 75 ]; then
        store_busy=1
      elif [ "$s_rc" -ne 0 ]; then
        exit "$s_rc"
      fi
    fi
  done
fi

# 4. Opportunistic Phase-2 repo repair (`funes v1.18.0+`).
if printf '%s' "$config_help" | grep -q "record-worktree"; then
  if funes index --help 2>/dev/null | grep -q -- "--repair-repos"; then
    rep_args=(index --repair-repos)
    [ "$yes_flag" -eq 1 ] && rep_args+=(--yes)
    rep_rc=0
    run_funes_index "${rep_args[@]}" || rep_rc=$?
    if [ "$rep_rc" -eq 75 ]; then
      store_busy=1
    elif [ "$rep_rc" -ne 0 ]; then
      exit "$rep_rc"
    fi
  fi
fi

# 5. Push current-repo chunks to the per-repo remote (unless --local-only).
secret_held=0
push_rc=0
if [ "$local_only" -eq 0 ]; then
  push_args=(push --current-repo)
  [ "$yes_flag" -eq 1 ] && push_args+=(--yes)
  push_out=""
  push_out="$(cd -- "$repo" && funes "${push_args[@]}" </dev/null 2>&1)" || push_rc=$?
  [ -n "$push_out" ] && printf '%s\n' "$push_out"
  if [ "$push_rc" -eq 2 ]; then
    secret_held=1
  elif printf '%s' "$push_out" | grep -qiE 'held back [0-9]+ row\(s\).*secret'; then
    secret_held=1
  fi
  if [ "$push_rc" -ne 0 ] && [ "$push_rc" -ne 2 ]; then
    exit "$push_rc"
  fi
fi

# 6. Emit concise Sync & Attribution Receipt.
SM_RCPT_REPO="$repo" \
SM_RCPT_REPO_ID="$repo_id" \
SM_RCPT_REPO_IDENT="$repo_ident" \
SM_RCPT_LOCAL_ONLY="$local_only" \
SM_RCPT_SECRET_HELD="$secret_held" \
SM_RCPT_STORE_BUSY="$store_busy" \
SM_RCPT_FUNES_HOME="$fhome" \
SM_RCPT_SCRIPT_DIR="$script_dir" \
PYTHONDONTWRITEBYTECODE=1 python3 -B - <<'PYEOF'
import os
import pathlib
import re
import subprocess
import sys

sys.dont_write_bytecode = True

repo_dir = os.environ["SM_RCPT_REPO"]
repo_id = os.environ["SM_RCPT_REPO_ID"]
repo_ident = os.environ.get("SM_RCPT_REPO_IDENT", "").strip()
local_only = os.environ["SM_RCPT_LOCAL_ONLY"] == "1"
secret_held = int(os.environ["SM_RCPT_SECRET_HELD"] or "0")
store_busy = int(os.environ["SM_RCPT_STORE_BUSY"] or "0")
fhome = pathlib.Path(os.environ["SM_RCPT_FUNES_HOME"])
script_dir = pathlib.Path(os.environ["SM_RCPT_SCRIPT_DIR"])

HARNESS_ORDER = ["secondmate-audit", "claude", "pi", "agy"]
ROW_RE = re.compile(r"^\[([^\]]+)\]\s+(\S+)\s+(?:(\S+)\s+)?(\d+)\s+turns\s+(\S+)\s*$")
TRAILER_RE = re.compile(r"^(\d+)\s+of\s+(\d+)\s+sessions\s+—.*--offset\s+(\d+)")
UNEMBED_RE = re.compile(r"(\d+)\s+chunks?\s+awaiting\s+embedding")


def norm_harness(h: str) -> str:
    return "claude" if h == "claude_code" else h


def resolve_remote_label() -> str:
    if local_only:
        return "local-only"
    try:
        chk = subprocess.run(
            [str(script_dir / "init-repo-funes.sh"), "--repo", repo_dir, "--check"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        out = chk.stdout.strip()
        if ":" in out:
            state, val = out.split(":", 1)
            if state == "TRUSTED":
                return val
            if state == "UNTRUSTED":
                return f"{val} (untrusted)"
            if state == "OVERRIDDEN":
                return f"{val} (overridden in .funes.toml)"
    except Exception:
        pass
    cfg = fhome / "config.toml"
    if cfg.is_file() and repo_id != "local":
        try:
            in_sec = False
            for line in cfg.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith("["):
                    in_sec = s.startswith("[repo_remotes]")
                    continue
                if in_sec and "=" in s:
                    k, v = s.split("=", 1)
                    if k.strip().strip('"').strip("'").lower() == repo_id.lower():
                        return v.split("#", 1)[0].strip().strip('"').strip("'")
        except OSError:
            pass
    return "current-repo"


def count_undrained_spools() -> int:
    spool_root = fhome / "spool"
    if not spool_root.is_dir() or spool_root.is_symlink():
        return 0
    total = 0
    try:
        for hdir in spool_root.iterdir():
            if not hdir.is_dir() or hdir.is_symlink():
                continue
            for ent in hdir.iterdir():
                if ent.name.endswith(".funes.jsonl") and ent.is_file() and not ent.is_symlink():
                    total += 1
    except OSError:
        pass
    return total


OFFLINE_BANNERS = (
    "unreachable — recalling from your local memory",
    "unreachable — showing your local memory instead",
)


def query_sessions(extra_args, cwd=None):
    """Return (available: bool, rows: list of (harness, origin_or_empty, sid))."""
    rows = []
    seen_sids = set()
    offset = 0
    for _ in range(5):
        cmd = ["funes", "sessions", *extra_args, "--limit", "200", "--offset", str(offset)]
        try:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd=cwd, timeout=30)
        except Exception:
            return False, []
        if p.returncode != 0:
            return False, []
        text = p.stdout
        if not text.strip():
            # Stubbed funes in unit tests produces empty stdout -> gracefully mark unavailable.
            return False, []
        lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
        head_lines = [ln for ln in lines if ln.strip()][:5]
        if "--current-repo" in extra_args and any(
            banner in ln for ln in head_lines for banner in OFFLINE_BANNERS
        ):
            return False, []
        next_offset = None
        for line in lines:
            m = ROW_RE.match(line)
            if m:
                h = norm_harness(m.group(2))
                origin = m.group(3) or ""
                sid = m.group(5)
                if sid not in seen_sids:
                    seen_sids.add(sid)
                    rows.append((h, origin, sid))
                continue
            tm = TRAILER_RE.match(line.strip())
            if tm:
                next_offset = int(tm.group(3))
        if next_offset is None or next_offset <= offset:
            break
        offset = next_offset
    return True, rows


def query_unembedded() -> int:
    try:
        p = subprocess.run(["funes", "status"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    except Exception:
        return 0
    if p.returncode != 0 or not p.stdout:
        return 0
    m = UNEMBED_RE.search(p.stdout)
    return int(m.group(1)) if m else 0


remote_label = resolve_remote_label()
undrained_spool = count_undrained_spools()
unembedded = query_unembedded()

local_all_ok, all_local_rows = query_sessions(["--memory", "local"])
unattributed_cwd = 0
local_ok = local_all_ok
local_by_sid = {}
if local_all_ok:
    for h, origin, sid in all_local_rows:
        if "/" not in origin:
            unattributed_cwd += 1
        if repo_id == "local" or any(tok.lower() == repo_id.lower() for tok in origin.split()):
            local_by_sid[sid] = h

if repo_id != "local" and repo_ident:
    exact_local_ok, repo_local_rows = query_sessions(["--memory", "local", "--repo", repo_ident])
    if exact_local_ok:
        local_ok = True
        for h, origin, sid in repo_local_rows:
            if "/" in origin:
                local_by_sid.setdefault(sid, h)

local_counts = {h: 0 for h in HARNESS_ORDER}
for h in local_by_sid.values():
    local_counts[h] = local_counts.get(h, 0) + 1

remote_ok = False
remote_counts = {h: 0 for h in HARNESS_ORDER}
if not local_only and repo_id != "local":
    rem_all_ok, rem_all_rows = query_sessions(["--current-repo"], cwd=repo_dir)
    if rem_all_ok:
        remote_ok = True
        rem_by_sid = {}
        for h, origin, sid in rem_all_rows:
            if any(tok.lower() == repo_id.lower() for tok in origin.split()):
                rem_by_sid[sid] = h
        if repo_ident:
            rem_exact_ok, rem_exact_rows = query_sessions(
                ["--current-repo", "--repo", repo_ident], cwd=repo_dir
            )
            if rem_exact_ok:
                for h, origin, sid in rem_exact_rows:
                    if "/" in origin:
                        rem_by_sid.setdefault(sid, h)
        for h in rem_by_sid.values():
            remote_counts[h] = remote_counts.get(h, 0) + 1

print(f"--- Sync & Attribution Receipt ({repo_id} -> {remote_label}) ---")
parts = []
for h in HARNESS_ORDER + sorted(k for k in set(local_counts) | set(remote_counts) if k not in HARNESS_ORDER):
    l_str = str(local_counts.get(h, 0)) if local_ok else "n/a"
    r_str = "-" if local_only else (str(remote_counts.get(h, 0)) if remote_ok else "n/a")
    parts.append(f"{h}={l_str}/{r_str}")
print("  sessions (local/remote): " + "  ".join(parts))

warnings = []
if store_busy > 0:
    warnings.append("store_busy=1")
if undrained_spool > 0:
    warnings.append(f"undrained_spool={undrained_spool}")
if unembedded > 0:
    warnings.append(f"unembedded={unembedded}")
if unattributed_cwd > 0:
    warnings.append(f"unattributed_cwd={unattributed_cwd} (repo=\"\")")
if secret_held > 0:
    warnings.append("secret_held=1 (run `funes scrub` then re-sync)")
if warnings:
    print("  WARNING: " + "; ".join(warnings))
else:
    print("  warnings: none")
PYEOF

if [ "$push_rc" -eq 2 ]; then
  exit 2
fi
