#!/usr/bin/env bash
# os-sandbox.sh -- OS-kernel filesystem write-confinement wrapper for Maker worktrees.
#
# Defense-in-depth behind `mark-maker.sh` + `scope-guard.py`:
#   - macOS: Apple Seatbelt `/usr/bin/sandbox-exec` using `-D KEY=VALUE` parameters
#            (zero path interpolation into SBPL source).
#   - Linux: Bubblewrap `bwrap` with read-only `/` + writable bind mounts on `<wt>`
#            and read-only masks over `<git-common-dir>/{hooks,config,info}`.
#
# Usage:
#   os-sandbox.sh --worktree <wt> [--allow-path <dir>...] [--allow-git-commit]
#                 [--deny-net] [--require-sandbox | --best-effort] [--dry-run] -- <cmd...>
#   os-sandbox.sh --probe
#   os-sandbox.sh --selfcheck
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  os-sandbox.sh --worktree <wt> [--allow-path <dir>...] [--allow-git-commit]
                [--deny-net] [--require-sandbox | --best-effort] [--dry-run] -- <cmd...>
  os-sandbox.sh --probe
  os-sandbox.sh --selfcheck
EOF
}

_canonical_existing_dir_nosymlink() {
  python3 - "$1" "$2" <<'PYEOF'
import os, stat, sys
raw, label = sys.argv[1], sys.argv[2]
if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
    sys.stderr.write(f"os-sandbox: invalid {label}: contains control characters or empty\n")
    raise SystemExit(2)
try:
    st = os.lstat(raw)
except OSError as exc:
    sys.stderr.write(f"os-sandbox: {label} does not exist: {raw} ({exc})\n")
    raise SystemExit(2)
if stat.S_ISLNK(st.st_mode):
    sys.stderr.write(f"os-sandbox: {label} must not be a symlink: {raw}\n")
    raise SystemExit(2)
if not stat.S_ISDIR(st.st_mode):
    sys.stderr.write(f"os-sandbox: {label} is not a directory: {raw}\n")
    raise SystemExit(2)
real = os.path.realpath(raw)
if "\n" in real or "\r" in real or "\x00" in real:
    sys.stderr.write(f"os-sandbox: canonical {label} contains control characters\n")
    raise SystemExit(2)
print(real)
PYEOF
}

_emit_sbpl_profile() {
  local extra_count="$1" allow_git_commit="$2" deny_net="$3" allow_creds="$4" has_common="$5" wt_git_is_dir="${6:-0}"
  cat <<'SBPL_HEAD'
(version 1)
(allow default)
SBPL_HEAD
  if [ "$deny_net" = 1 ]; then
    cat <<'SBPL_NET'
(deny network-outbound (remote ip))
(allow network-outbound (remote unix-socket))
SBPL_NET
  fi
  if [ "$allow_creds" != 1 ]; then
    cat <<'SBPL_CREDS'
(deny file-read-data
  (subpath (param "CRED_SSH"))
  (subpath (param "CRED_AWS"))
  (subpath (param "CRED_GNUPG"))
  (subpath (param "CRED_GCLOUD"))
  (subpath (param "CRED_GH"))
  (literal (param "CRED_GIT_CREDS"))
  (literal (param "CRED_NETRC"))
  (subpath (param "CRED_KEYCHAINS")))
SBPL_CREDS
  fi
  cat <<'SBPL_WRITE_BASE'
(deny file-write*)
(allow file-write*
  (literal "/dev/null")
  (literal "/dev/zero")
  (literal "/dev/tty")
  (literal "/dev/urandom")
  (literal "/dev/random")
  (subpath "/private/tmp")
  (subpath "/tmp")
  (subpath (param "RUN_TMPDIR"))
  (subpath (param "WT")))
SBPL_WRITE_BASE

  local idx=0
  while [ "$idx" -lt "$extra_count" ]; do
    printf '(allow file-write* (subpath (param "ALLOW_%s")))\n' "$idx"
    idx=$((idx + 1))
  done

  if [ "$allow_git_commit" = 1 ] && [ "$has_common" = 1 ]; then
    if [ "$wt_git_is_dir" = 1 ]; then
      cat <<'SBPL_GIT_ALLOW_PRIM'
(allow file-write*
  (subpath (param "GIT_COMMON_DIR")))
SBPL_GIT_ALLOW_PRIM
    else
      cat <<'SBPL_GIT_ALLOW_LINKED'
(allow file-write*
  (subpath (param "GIT_PRIV_DIR"))
  (subpath (param "GIT_COMMON_OBJECTS"))
  (subpath (param "GIT_COMMON_LOGS"))
  (subpath (param "GIT_COMMON_REFS_HEADS")))
SBPL_GIT_ALLOW_LINKED
    fi
  fi

  # Last-rule-wins in Seatbelt: protect scope-guard markers, linked-worktree .git pointer (or full .git when
  # --allow-git-commit is NOT set), and sensitive git internals (hooks, config*, commondir/gitdir, info, packed-refs, main/remotes)!
  cat <<'SBPL_PROTECT_MARKERS'
(deny file-write*
  (subpath (param "MARKERS_DIR")))
SBPL_PROTECT_MARKERS
  if [ "$allow_git_commit" != 1 ] || [ "$wt_git_is_dir" != 1 ]; then
    cat <<'SBPL_PROTECT_WT_GIT'
(deny file-write*
  (literal (param "WT_DOT_GIT"))
  (subpath (param "WT_DOT_GIT")))
SBPL_PROTECT_WT_GIT
  fi
  if [ "$has_common" = 1 ]; then
    cat <<'SBPL_PROTECT_GIT'
(deny file-write*
  (subpath (param "GIT_HOOKS_DIR"))
  (subpath (param "GIT_PRIV_HOOKS_DIR"))
  (literal (param "GIT_PRIV_COMMONDIR"))
  (literal (param "GIT_PRIV_GITDIR"))
  (literal (param "GIT_CONFIG_FILE"))
  (literal (param "GIT_CONFIG_LOCK"))
  (literal (param "GIT_CONFIG_WT"))
  (literal (param "GIT_PRIV_CONFIG_WT"))
  (subpath (param "GIT_INFO_DIR"))
  (literal (param "GIT_PACKED_REFS"))
  (literal (param "GIT_REF_MAIN"))
  (literal (param "GIT_REF_MASTER"))
  (subpath (param "GIT_REFS_REMOTES")))
SBPL_PROTECT_GIT
  fi
}

_probe_kernel_sandbox() {
  local uname_s
  uname_s="$(uname -s)"
  if [ "$uname_s" = "Darwin" ]; then
    if [ ! -x /usr/bin/sandbox-exec ]; then
      echo "UNAVAILABLE: /usr/bin/sandbox-exec not present"
      return 1
    fi
    local err="" rc=0
    err="$(/usr/bin/sandbox-exec -p '(version 1)(allow default)' /usr/bin/true 2>&1)" || rc=$?
    if [ "$rc" = 0 ]; then
      echo "AVAILABLE: darwin-seatbelt (/usr/bin/sandbox-exec)"
      return 0
    fi
    echo "BLOCKED (rc=$rc): darwin-seatbelt cannot apply here (${err:-nested sandbox})"
    return 1
  elif [ "$uname_s" = "Linux" ]; then
    if ! command -v bwrap >/dev/null 2>&1; then
      echo "UNAVAILABLE: bwrap (bubblewrap) not installed on PATH"
      return 1
    fi
    local err="" rc=0
    err="$(bwrap --ro-bind / / --dev /dev --proc /proc /bin/true 2>&1)" || rc=$?
    if [ "$rc" = 0 ]; then
      echo "AVAILABLE: linux-bwrap ($(command -v bwrap))"
      return 0
    fi
    echo "BLOCKED (rc=$rc): linux-bwrap cannot create sandbox (${err:-userns restricted})"
    return 1
  else
    echo "UNAVAILABLE: unsupported OS '$uname_s'"
    return 1
  fi
}

_SC_TMP=""
_SC_OUTSIDE=""
_SBX_RUN_TMP=""
_cleanup_sc_tmp() {
  if [ -n "${_SC_TMP:-}" ] && [ -d "${_SC_TMP:-}" ]; then
    python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)" "$_SC_TMP" 2>/dev/null || true
  fi
  if [ -n "${_SC_OUTSIDE:-}" ] && [ -d "${_SC_OUTSIDE:-}" ]; then
    python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)" "$_SC_OUTSIDE" 2>/dev/null || true
  fi
}
_cleanup_sbx_run_tmp() {
  if [ -n "${_SBX_RUN_TMP:-}" ] && [ -d "${_SBX_RUN_TMP:-}" ]; then
    python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)" "$_SBX_RUN_TMP" 2>/dev/null || true
  fi
}

_run_selfcheck() {
  local fails=0 rc=0 tmp="" outside_dir=""
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/sm-os-sandbox-sc.XXXXXX")"
  _SC_TMP="$tmp"
  # Place outside_dir outside /tmp and outside the child's private RUN_TMPDIR so live kernel probe blocks writes on both macOS and Linux!
  if [ -n "${HOME:-}" ] && [ -d "${HOME}" ] && mkdir -p "${HOME}/.cache" 2>/dev/null; then
    outside_dir="$(mktemp -d "${HOME}/.cache/sm-os-sandbox-out.XXXXXX" 2>/dev/null || true)"
  fi
  if [ -z "$outside_dir" ]; then
    outside_dir="$tmp/outside"
    mkdir -p "$outside_dir"
  fi
  _SC_OUTSIDE="$outside_dir"
  trap _cleanup_sc_tmp EXIT

  mkdir -p "$tmp/wt" "$tmp/extra"
  ln -s "$tmp/wt" "$tmp/wt-link"

  # 1. Missing args / missing command / symlink worktree / root worktree must exit 2
  rc=0; "$0" >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: no-args exit $rc (want 2)"; fails=1; }
  rc=0; "$0" --worktree "$tmp/wt" -- >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: empty cmd exit $rc (want 2)"; fails=1; }
  rc=0; "$0" --worktree "$tmp/wt-link" -- /usr/bin/true >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: symlink worktree exit $rc (want 2)"; fails=1; }
  rc=0; "$0" --worktree / -- /usr/bin/true >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: '/' worktree exit $rc (want 2)"; fails=1; }
  if [ -n "${HOME:-}" ] && [ -d "${HOME}" ]; then
    rc=0; "$0" --worktree "$HOME" -- /usr/bin/true >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: HOME worktree exit $rc (want 2)"; fails=1; }
  fi

  # 2. Git linked-worktree dry-run inspection: verify hooks/config/markers/creds protections exist
  git -C "$tmp" init -q -b main "$tmp/primary"
  git -C "$tmp/primary" config user.email t@example.com
  git -C "$tmp/primary" config user.name Tester
  echo hi > "$tmp/primary/a.txt"
  git -C "$tmp/primary" add -A && git -C "$tmp/primary" commit -qm init
  git -C "$tmp/primary" worktree add -q -b sm/test-wt "$tmp/linked-wt" main

  mkdir -p "$tmp/fake-home/.secondmate-markers" "$tmp/fake-home/.ssh"
  local dry=""
  dry="$(HOME="$tmp/fake-home" "$0" --worktree "$tmp/linked-wt" --allow-path "$tmp/extra" --allow-git-commit --deny-net --dry-run -- /bin/echo ok 2>&1)" || { echo "FAIL: --dry-run failed"; fails=1; }
  echo "$dry" | grep -q "GIT_HOOKS_DIR\|hooks" || { echo "FAIL: --dry-run missing git hooks protection"; fails=1; }
  echo "$dry" | grep -q "MARKERS_DIR\|\.secondmate-markers" || { echo "FAIL: --dry-run missing .secondmate-markers protection"; fails=1; }

  # 3. On macOS, verify SBPL syntax compiles cleanly via /usr/bin/sandbox-exec (syntax error = 65; nested apply = 71)
  if [ "$(uname -s)" = "Darwin" ] && [ -x /usr/bin/sandbox-exec ]; then
    local bad_rc=0
    /usr/bin/sandbox-exec -p '(version 1)(definitely-invalid-sbpl-form)' /usr/bin/true >/dev/null 2>&1 || bad_rc=$?
    [ "$bad_rc" = 65 ] || { echo "FAIL: expected sandbox-exec syntax error rc=65, got $bad_rc"; fails=1; }

    local sbpl_prof="" comp_rc=0
    sbpl_prof="$(_emit_sbpl_profile 1 1 1 0 1 0)"
    /usr/bin/sandbox-exec \
      -D WT="$tmp/linked-wt" \
      -D WT_DOT_GIT="$tmp/linked-wt/.git" \
      -D RUN_TMPDIR="$tmp" \
      -D ALLOW_0="$tmp/extra" \
      -D GIT_PRIV_DIR="$tmp/primary/.git/worktrees/linked-wt" \
      -D GIT_COMMON_DIR="$tmp/primary/.git" \
      -D GIT_COMMON_OBJECTS="$tmp/primary/.git/objects" \
      -D GIT_COMMON_LOGS="$tmp/primary/.git/logs" \
      -D GIT_COMMON_REFS_HEADS="$tmp/primary/.git/refs/heads" \
      -D GIT_HOOKS_DIR="$tmp/primary/.git/hooks" \
      -D GIT_PRIV_HOOKS_DIR="$tmp/primary/.git/worktrees/linked-wt/hooks" \
      -D GIT_PRIV_COMMONDIR="$tmp/primary/.git/worktrees/linked-wt/commondir" \
      -D GIT_PRIV_GITDIR="$tmp/primary/.git/worktrees/linked-wt/gitdir" \
      -D GIT_CONFIG_FILE="$tmp/primary/.git/config" \
      -D GIT_CONFIG_LOCK="$tmp/primary/.git/config.lock" \
      -D GIT_CONFIG_WT="$tmp/primary/.git/config.worktree" \
      -D GIT_PRIV_CONFIG_WT="$tmp/primary/.git/worktrees/linked-wt/config.worktree" \
      -D GIT_INFO_DIR="$tmp/primary/.git/info" \
      -D GIT_PACKED_REFS="$tmp/primary/.git/packed-refs" \
      -D GIT_REF_MAIN="$tmp/primary/.git/refs/heads/main" \
      -D GIT_REF_MASTER="$tmp/primary/.git/refs/heads/master" \
      -D GIT_REFS_REMOTES="$tmp/primary/.git/refs/remotes" \
      -D MARKERS_DIR="${HOME:-/var/empty}/.secondmate-markers" \
      -D CRED_SSH="${HOME:-/var/empty}/.ssh" \
      -D CRED_AWS="${HOME:-/var/empty}/.aws" \
      -D CRED_GNUPG="${HOME:-/var/empty}/.gnupg" \
      -D CRED_GCLOUD="${HOME:-/var/empty}/.config/gcloud" \
      -D CRED_GH="${HOME:-/var/empty}/.config/gh" \
      -D CRED_GIT_CREDS="${HOME:-/var/empty}/.git-credentials" \
      -D CRED_NETRC="${HOME:-/var/empty}/.netrc" \
      -D CRED_KEYCHAINS="${HOME:-/var/empty}/Library/Keychains" \
      -p "$sbpl_prof" /usr/bin/true >/dev/null 2>&1 || comp_rc=$?
    if [ "$comp_rc" = 64 ] || [ "$comp_rc" = 65 ]; then
      echo "FAIL: generated SBPL failed to compile (rc=$comp_rc)"
      fails=1
    fi
  fi

  # 4. Live kernel enforcement test when --probe succeeds; otherwise verify --require-sandbox fails closed and --best-effort warns
  if "$0" --probe >/dev/null 2>&1; then
    "$0" --worktree "$tmp/linked-wt" -- python3 -c 'import pathlib,sys; (pathlib.Path(sys.argv[1])/"ok.txt").write_text("1")' "$tmp/linked-wt" >/dev/null 2>&1 \
      || { echo "FAIL: write inside worktree should succeed"; fails=1; }
    rc=0
    "$0" --worktree "$tmp/linked-wt" -- python3 -c 'import pathlib,sys; (pathlib.Path(sys.argv[1])/"pwn.txt").write_text("1")' "$outside_dir" >/dev/null 2>&1 || rc=$?
    [ "$rc" != 0 ] || { echo "FAIL: write outside worktree was NOT blocked"; fails=1; }
    rc=0
    "$0" --worktree "$tmp/linked-wt" --allow-git-commit -- python3 -c 'import pathlib,sys; (pathlib.Path(sys.argv[1])/"pre-commit").write_text("1")' "$tmp/primary/.git/hooks" >/dev/null 2>&1 || rc=$?
    [ "$rc" != 0 ] || { echo "FAIL: write to .git/hooks was NOT blocked"; fails=1; }
    [ "$fails" = 0 ] && echo "OK (os-sandbox selfcheck; live kernel enforcement verified)"
  else
    rc=0
    "$0" --worktree "$tmp/linked-wt" --require-sandbox -- /usr/bin/true >/dev/null 2>&1 || rc=$?
    [ "$rc" = 2 ] || { echo "FAIL: --require-sandbox did not exit 2 when kernel sandbox unavailable (got $rc)"; fails=1; }
    local be_out=""
    be_out="$("$0" --worktree "$tmp/linked-wt" --best-effort -- /bin/echo fallback-ok 2>&1)" || { echo "FAIL: --best-effort failed"; fails=1; }
    echo "$be_out" | grep -q "WARNING: os-sandbox" || { echo "FAIL: --best-effort did not emit loud stderr warning"; fails=1; }
    echo "$be_out" | grep -q "fallback-ok" || { echo "FAIL: --best-effort did not execute inner command"; fails=1; }
    [ "$fails" = 0 ] && echo "OK (os-sandbox selfcheck; live kernel probe skipped: nested sandbox / userns restricted)"
  fi

  git -C "$tmp/primary" worktree remove --force "$tmp/linked-wt" >/dev/null 2>&1 || true
  return "$fails"
}

worktree=""
allow_paths=()
allow_git_commit=0
deny_net=0
require_sandbox=1
dry_run=0

if [ "${1:-}" = "--selfcheck" ] || [ "${1:-}" = "selfcheck" ]; then
  _run_selfcheck
  exit $?
fi
if [ "${1:-}" = "--probe" ]; then
  _probe_kernel_sandbox
  exit $?
fi
if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  usage
  exit 0
fi

while [ $# -gt 0 ]; do
  case "$1" in
    --worktree) [ $# -ge 2 ] || { echo "os-sandbox: --worktree requires a path" >&2; exit 2; }; worktree="$2"; shift 2;;
    --allow-path|--allow-write) [ $# -ge 2 ] || { echo "os-sandbox: $1 requires a path" >&2; exit 2; }; allow_paths+=("$2"); shift 2;;
    --allow-git-commit) allow_git_commit=1; shift;;
    --deny-net) deny_net=1; shift;;
    --require-sandbox) require_sandbox=1; shift;;
    --best-effort|--allow-nested-fallback) require_sandbox=0; shift;;
    --dry-run) dry_run=1; shift;;
    --) shift; break;;
    *) echo "os-sandbox: unknown argument '$1'" >&2; exit 2;;
  esac
done

[ -n "$worktree" ] || { echo "os-sandbox: --worktree <dir> is required" >&2; exit 2; }
[ $# -ge 1 ] || { echo "os-sandbox: missing command after '--'" >&2; exit 2; }

wt_real="$(_canonical_existing_dir_nosymlink "$worktree" "--worktree")" || exit 2
home_real=""
if [ -n "${HOME:-}" ] && [ -d "${HOME}" ]; then
  home_real="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$HOME")"
fi

case "$wt_real" in
  /|/Users|/home|/var|/private|/private/var|/etc|/private/etc|/System|/usr|/tmp|/private/tmp)
    echo "os-sandbox: refusing over-broad --worktree '$wt_real'" >&2
    exit 2
    ;;
esac
if [ -n "$home_real" ] && [ "$wt_real" = "$home_real" ]; then
  echo "os-sandbox: refusing --worktree equal to HOME ($home_real)" >&2
  exit 2
fi

canon_allow=()
for _ap in "${allow_paths[@]+"${allow_paths[@]}"}"; do
  _ap_real="$(_canonical_existing_dir_nosymlink "$_ap" "--allow-path")" || exit 2
  case "$_ap_real" in
    /|/Users|/home|/var|/private|/private/var|/etc|/private/etc|/System|/usr)
      echo "os-sandbox: refusing over-broad --allow-path '$_ap_real'" >&2
      exit 2
      ;;
  esac
  if [ -n "$home_real" ] && [ "$_ap_real" = "$home_real" ]; then
    echo "os-sandbox: refusing --allow-path equal to HOME ($home_real)" >&2
    exit 2
  fi
  canon_allow+=("$_ap_real")
done

# Inspect git metadata if <wt> is inside a git repo
has_common=0
wt_git_is_dir=0
git_priv_real=""
git_common_real=""
if [ -d "$wt_real/.git" ] && [ ! -L "$wt_real/.git" ]; then
  wt_git_is_dir=1
fi
if env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE GIT_TERMINAL_PROMPT=0 git -C "$wt_real" -c core.fsmonitor=false -c core.hooksPath=/dev/null rev-parse --git-dir >/dev/null 2>&1; then
  _gd_raw="$(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE GIT_TERMINAL_PROMPT=0 git -C "$wt_real" -c core.fsmonitor=false -c core.hooksPath=/dev/null rev-parse --git-dir)"
  _gcd_raw="$(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE GIT_TERMINAL_PROMPT=0 git -C "$wt_real" -c core.fsmonitor=false -c core.hooksPath=/dev/null rev-parse --git-common-dir)"
  git_priv_real="$(python3 -c 'import os,sys; p=sys.argv[2]; print(os.path.realpath(p if os.path.isabs(p) else os.path.join(sys.argv[1], p)))' "$wt_real" "$_gd_raw")"
  git_common_real="$(python3 -c 'import os,sys; p=sys.argv[2]; print(os.path.realpath(p if os.path.isabs(p) else os.path.join(sys.argv[1], p)))' "$wt_real" "$_gcd_raw")"
  has_common=1
fi

# Allocate an isolated per-invocation 0700 temp directory for RUN_TMPDIR (never exposing sibling dirs in parent $TMPDIR!)
if [ "$dry_run" = 1 ]; then
  run_tmpdir="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "${TMPDIR:-/tmp}")/sm-sbx-dryrun"
else
  _SBX_RUN_TMP="$(mktemp -d "${TMPDIR:-/tmp}/sm-sbx-tmp.XXXXXX")"
  chmod 0700 "$_SBX_RUN_TMP"
  trap _cleanup_sbx_run_tmp EXIT
  run_tmpdir="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$_SBX_RUN_TMP")"
fi
home_anchor="${home_real:-/var/empty}"
allow_creds="${SM_MAKER_ALLOW_CREDS:-0}"

uname_s="$(uname -s)"
if [ "$uname_s" = "Darwin" ]; then
  sbpl_text="$(_emit_sbpl_profile "${#canon_allow[@]}" "$allow_git_commit" "$deny_net" "$allow_creds" "$has_common" "$wt_git_is_dir")"
  d_args=(
    -D "WT=$wt_real"
    -D "WT_DOT_GIT=$wt_real/.git"
    -D "RUN_TMPDIR=$run_tmpdir"
    -D "MARKERS_DIR=$home_anchor/.secondmate-markers"
    -D "CRED_SSH=$home_anchor/.ssh"
    -D "CRED_AWS=$home_anchor/.aws"
    -D "CRED_GNUPG=$home_anchor/.gnupg"
    -D "CRED_GCLOUD=$home_anchor/.config/gcloud"
    -D "CRED_GH=$home_anchor/.config/gh"
    -D "CRED_GIT_CREDS=$home_anchor/.git-credentials"
    -D "CRED_NETRC=$home_anchor/.netrc"
    -D "CRED_KEYCHAINS=$home_anchor/Library/Keychains"
  )
  _i=0
  for _ca in "${canon_allow[@]+"${canon_allow[@]}"}"; do
    d_args+=(-D "ALLOW_${_i}=$_ca")
    _i=$((_i + 1))
  done
  if [ "$has_common" = 1 ]; then
    d_args+=(
      -D "GIT_PRIV_DIR=$git_priv_real"
      -D "GIT_COMMON_DIR=$git_common_real"
      -D "GIT_COMMON_OBJECTS=$git_common_real/objects"
      -D "GIT_COMMON_LOGS=$git_common_real/logs"
      -D "GIT_COMMON_REFS_HEADS=$git_common_real/refs/heads"
      -D "GIT_HOOKS_DIR=$git_common_real/hooks"
      -D "GIT_PRIV_HOOKS_DIR=$git_priv_real/hooks"
      -D "GIT_PRIV_COMMONDIR=$git_priv_real/commondir"
      -D "GIT_PRIV_GITDIR=$git_priv_real/gitdir"
      -D "GIT_CONFIG_FILE=$git_common_real/config"
      -D "GIT_CONFIG_LOCK=$git_common_real/config.lock"
      -D "GIT_CONFIG_WT=$git_common_real/config.worktree"
      -D "GIT_PRIV_CONFIG_WT=$git_priv_real/config.worktree"
      -D "GIT_INFO_DIR=$git_common_real/info"
      -D "GIT_PACKED_REFS=$git_common_real/packed-refs"
      -D "GIT_REF_MAIN=$git_common_real/refs/heads/main"
      -D "GIT_REF_MASTER=$git_common_real/refs/heads/master"
      -D "GIT_REFS_REMOTES=$git_common_real/refs/remotes"
    )
  fi
  if [ "$dry_run" = 1 ]; then
    printf 'BACKEND: darwin-seatbelt\n'
    printf 'PARAM: %s\n' "${d_args[@]}"
    printf '%s\n' "$sbpl_text"
    exit 0
  fi
  if ! _probe_kernel_sandbox >/dev/null 2>&1; then
    if [ "$require_sandbox" = 1 ]; then
      echo "os-sandbox: kernel Seatbelt sandbox unavailable or nested-blocked (pass --best-effort only if outer sandbox is already verified)" >&2
      exit 2
    fi
    echo "WARNING: os-sandbox Seatbelt unavailable/nested; continuing under --best-effort without inner kernel layer" >&2
    _sb_rc=0
    TMPDIR="$run_tmpdir" "$@" || _sb_rc=$?
    exit "$_sb_rc"
  fi
  _sb_rc=0
  TMPDIR="$run_tmpdir" /usr/bin/sandbox-exec "${d_args[@]}" -p "$sbpl_text" "$@" || _sb_rc=$?
  exit "$_sb_rc"

elif [ "$uname_s" = "Linux" ]; then
  bw_args=(--ro-bind / / --dev /dev --proc /proc --tmpfs /tmp --bind "$wt_real" "$wt_real")
  if [ "$run_tmpdir" != "/tmp" ] && [[ "$run_tmpdir" == /tmp/* ]]; then
    bw_args+=(--dir "$run_tmpdir")
  elif [ -d "$run_tmpdir" ] && [ "$run_tmpdir" != "/tmp" ]; then
    bw_args+=(--bind "$run_tmpdir" "$run_tmpdir")
  fi
  for _ca in "${canon_allow[@]+"${canon_allow[@]}"}"; do
    bw_args+=(--bind "$_ca" "$_ca")
  done
  if [ "$has_common" = 1 ]; then
    if [ "$allow_git_commit" = 1 ]; then
      if [ "$wt_git_is_dir" = 1 ]; then
        [ -d "$git_common_real" ] && bw_args+=(--bind "$git_common_real" "$git_common_real")
      else
        # Linked worktree: keep shared git-common-dir read-only by default and bind objects, logs, and refs/heads
        # (with refs/heads/main and refs/heads/master masked read-only below)!
        [ -d "$git_common_real" ] && bw_args+=(--ro-bind "$git_common_real" "$git_common_real")
        for _rw_sub in objects logs refs/heads; do
          [ -d "$git_common_real/$_rw_sub" ] && bw_args+=(--bind "$git_common_real/$_rw_sub" "$git_common_real/$_rw_sub")
        done
        [ -d "$git_priv_real" ] && bw_args+=(--bind "$git_priv_real" "$git_priv_real")
      fi
    else
      [ -e "$wt_real/.git" ] && bw_args+=(--ro-bind "$wt_real/.git" "$wt_real/.git")
      [ -d "$git_common_real" ] && bw_args+=(--ro-bind "$git_common_real" "$git_common_real")
    fi
    if [ "$wt_git_is_dir" != 1 ] && [ -e "$wt_real/.git" ]; then
      bw_args+=(--ro-bind "$wt_real/.git" "$wt_real/.git")
    fi
    _seen_ro=":"
    for _ro_existing in \
      "$git_common_real/hooks" \
      "$git_priv_real/hooks" \
      "$git_common_real/info" \
      "$git_common_real/refs/remotes" \
      "$git_common_real/config" \
      "$git_common_real/config.lock" \
      "$git_common_real/config.worktree" \
      "$git_priv_real/config.worktree" \
      "$git_priv_real/commondir" \
      "$git_priv_real/gitdir" \
      "$git_common_real/packed-refs" \
      "$git_common_real/refs/heads/main" \
      "$git_common_real/refs/heads/master"; do
      if [ -e "$_ro_existing" ]; then
        case "$_seen_ro" in
          *":$_ro_existing:"*) ;;
          *)
            _seen_ro="${_seen_ro}${_ro_existing}:"
            bw_args+=(--ro-bind "$_ro_existing" "$_ro_existing")
            ;;
        esac
      fi
    done
  fi
  if [ -d "$home_anchor/.secondmate-markers" ]; then
    bw_args+=(--ro-bind "$home_anchor/.secondmate-markers" "$home_anchor/.secondmate-markers")
  fi
  if [ "$allow_creds" != 1 ]; then
    for _cred in "$home_anchor/.ssh" "$home_anchor/.aws" "$home_anchor/.gnupg" "$home_anchor/.config/gcloud" "$home_anchor/.config/gh"; do
      [ -d "$_cred" ] && bw_args+=(--tmpfs "$_cred" --remount-ro "$_cred")
    done
    for _cfile in "$home_anchor/.git-credentials" "$home_anchor/.netrc"; do
      [ -f "$_cfile" ] && bw_args+=(--ro-bind /dev/null "$_cfile")
    done
  fi
  [ "$deny_net" = 1 ] && bw_args+=(--unshare-net)
  if [ "$dry_run" = 1 ]; then
    printf 'BACKEND: linux-bwrap\n'
    printf 'ARG: %s\n' "${bw_args[@]}" -- "$@"
    exit 0
  fi
  if ! _probe_kernel_sandbox >/dev/null 2>&1; then
    if [ "$require_sandbox" = 1 ]; then
      echo "os-sandbox: bwrap kernel sandbox unavailable or userns restricted (pass --best-effort only if outer container is already verified)" >&2
      exit 2
    fi
    echo "WARNING: os-sandbox bwrap unavailable/restricted; continuing under --best-effort without inner kernel layer" >&2
    _sb_rc=0
    TMPDIR="$run_tmpdir" "$@" || _sb_rc=$?
    exit "$_sb_rc"
  fi
  _sb_rc=0
  TMPDIR="$run_tmpdir" bwrap "${bw_args[@]}" -- "$@" || _sb_rc=$?
  exit "$_sb_rc"
else
  if [ "$dry_run" = 1 ]; then
    echo "BACKEND: unsupported ($uname_s)"
    exit 0
  fi
  if [ "$require_sandbox" = 1 ]; then
    echo "os-sandbox: unsupported OS '$uname_s' under --require-sandbox" >&2
    exit 2
  fi
  echo "WARNING: os-sandbox unsupported on '$uname_s'; continuing under --best-effort" >&2
  _sb_rc=0
  TMPDIR="$run_tmpdir" "$@" || _sb_rc=$?
  exit "$_sb_rc"
fi
