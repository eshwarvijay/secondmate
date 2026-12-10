#!/usr/bin/env bash
# Run a PR's own test command as a SEPARATE, unprivileged OS user so it cannot touch the reviewer's files or credentials.
#   run-pr-tests.sh --user U --workspace W --log FILE -- '<test command>'
# Fails closed (exit 2, nothing run) unless `sudo -n -u U` works AND an isolation self-test passes as U:
#   - TCP connect to the cloud metadata server (169.254.169.254:80) must fail;  - $SM_TOOLS_DIR, $RUNNER_TEMP and W must not be writable.
# Then: wipe U's work dir, copy W into it (tar: symlinks are archived, never followed), run the command with a scrubbed env,
# tee stdout+stderr to FILE, ALWAYS kill every remaining process of U and remove its work dir. Exit status = the test command's.
# Env: SM_TOOLS_DIR, RUNNER_TEMP (required); SM_PR_TEST_HOME_BASE (default /home); SM_PR_TEST_PROBE (default 169.254.169.254:80, tests only).
set -euo pipefail
die() { echo "run-pr-tests: $*" >&2; exit 2; }
SAFE_PATH=/usr/local/bin:/usr/bin:/bin

if [ "${1:-}" = "--selfcheck" ]; then
  fails=0; t="$(mktemp -d)"; here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  trap 'chmod -R u+rwX "$t" 2>/dev/null; rm -rf "$t"' EXIT
  me="$(id -un)"; u=""
  for c in nobody daemon _nobody; do [ "$c" != "$me" ] && [ "$(id -u "$c" 2>/dev/null || echo 0)" != 0 ] && { u="$c"; break; }; done
  [ -n "$u" ] || { echo "SKIP: no unprivileged user to name"; exit 0; }
  mkdir -p "$t/bin" "$t/ws/sub" "$t/tools" "$t/rt" "$t/home/$u"
  cat > "$t/bin/sudo" <<'SHIM'
#!/usr/bin/env bash
# fake sudo: log argv, drop `-n -u U [-H]`, never really switch user; pkill/pgrep are simulated (must never hit the real user).
echo "$*" >> "$FAKE_SUDO_LOG"; [ -z "${FAKE_SUDO_FAIL:-}" ] || exit 1
[ "$1" = -n ] && [ "$2" = -u ] || exit 1; shift 3; [ "${1:-}" != -H ] || shift
case "$1" in pkill) exit 0 ;; pgrep) exit 1 ;; esac
exec "$@"
SHIM
  chmod +x "$t/bin/sudo"; echo hello > "$t/ws/a.txt"; ln -s /etc/passwd "$t/ws/link"; chmod -R a-w "$t/ws" "$t/tools" "$t/rt"
  run() { # run <extra env...> -- <command>; logs to $t/log
    env PATH="$t/bin:$PATH" FAKE_SUDO_LOG="$t/sudo.log" SM_TOOLS_DIR="$t/tools" RUNNER_TEMP="$t/rt" SM_PR_TEST_HOME_BASE="$t/home" \
      SM_PR_TEST_PROBE=127.0.0.1:1 GITHUB_TOKEN=leak-me "$@"
  }
  : > "$t/sudo.log"
  rc=0; run "$here/run-pr-tests.sh" --user "$u" --workspace "$t/ws" --log "$t/log" -- 'cat a.txt; test -L link && echo LINK-KEPT; env; exit 7' >/dev/null 2>&1 || rc=$?
  [ "$rc" = 7 ] || { echo "FAIL: exit status not passed through ($rc)"; fails=1; }
  grep -q '^hello$' "$t/log" && grep -q LINK-KEPT "$t/log" || { echo "FAIL: workspace not copied faithfully"; fails=1; }
  grep -q 'leak-me\|GITHUB_TOKEN' "$t/log" && { echo "FAIL: environment not scrubbed"; fails=1; }
  [ ! -e "$t/home/$u/work" ] || { echo "FAIL: work dir left behind"; fails=1; }
  grep -q -- "-n -u $u -H env -i HOME=$t/home/$u " "$t/sudo.log" || { echo "FAIL: command not run via sudo -n -u U -H env -i"; fails=1; }
  grep -q '^-n -u [^ ]* pkill -KILL -u ' "$t/sudo.log" || { echo "FAIL: remaining processes not killed"; fails=1; }
  # isolation self-test failure (metadata server reachable) => exit 2 and the command never runs
  python3 -c 'import socket,time;s=socket.socket();s.bind(("127.0.0.1",0));s.listen();print(s.getsockname()[1],flush=True);time.sleep(30)' > "$t/port" &
  srv=$!; for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s "$t/port" ] && break; sleep 0.2; done
  rc=0; run SM_PR_TEST_PROBE="127.0.0.1:$(cat "$t/port")" "$here/run-pr-tests.sh" --user "$u" --workspace "$t/ws" --log "$t/log2" -- 'echo RAN' >/dev/null 2>&1 || rc=$?
  kill "$srv" 2>/dev/null || true; wait "$srv" 2>/dev/null || true
  { [ "$rc" = 2 ] && ! grep -q RAN "$t/log2" 2>/dev/null; } || { echo "FAIL: reachable metadata server did not abort ($rc)"; fails=1; }
  rc=0; run FAKE_SUDO_FAIL=1 "$here/run-pr-tests.sh" --user "$u" --workspace "$t/ws" --log "$t/log3" -- 'echo RAN' >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && ! grep -q RAN "$t/log3" 2>/dev/null; } || { echo "FAIL: unusable sudo did not fail closed ($rc)"; fails=1; }
  for bad in root "$me" no-such-user-xyz; do
    rc=0; run "$here/run-pr-tests.sh" --user "$bad" --workspace "$t/ws" --log "$t/log4" -- 'echo RAN' >/dev/null 2>&1 || rc=$?
    [ "$rc" = 2 ] || { echo "FAIL: --user $bad accepted ($rc)"; fails=1; }
  done
  [ "$fails" = 0 ] && echo "run-pr-tests selfcheck OK" && exit 0; exit 1
fi

user="" ws="" log="" cmd=""
while [ $# -gt 0 ]; do
  case "$1" in
    --user) user="${2:-}"; shift 2 ;; --workspace) ws="${2:-}"; shift 2 ;; --log) log="${2:-}"; shift 2 ;;
    --) shift; [ $# = 1 ] || die "exactly one test-command argument must follow --"; cmd="$1"; shift ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -n "$user" ] && [ -n "$ws" ] && [ -n "$log" ] && [ -n "$cmd" ] || die "usage: --user U --workspace W --log FILE -- '<test command>'"
[ -n "${SM_TOOLS_DIR:-}" ] && [ -n "${RUNNER_TEMP:-}" ] || die "SM_TOOLS_DIR and RUNNER_TEMP are required"
printf '%s' "$user" | grep -Eq '^[a-z_][a-z0-9_-]{0,31}$' || die "bad user name: $user"
uid="$(id -u "$user" 2>/dev/null)" || die "user $user does not exist"
[ "$uid" != 0 ] || die "refusing to run PR tests as root"
[ "$uid" != "$(id -u)" ] || die "pr-test user must differ from the current user ($(id -un))"
[ -d "$ws" ] || die "workspace not a directory: $ws"
[ -d "$SM_TOOLS_DIR" ] && [ -d "$RUNNER_TEMP" ] || die "SM_TOOLS_DIR/RUNNER_TEMP must be directories"
touch "$log" 2>/dev/null || die "cannot write log $log"
base="${SM_PR_TEST_HOME_BASE:-/home}"; home="$base/$user"; work="$home/work"
printf '%s' "$work" | grep -Eq '^/[A-Za-z0-9._/-]+$' || die "unsafe work dir path: $work"
command -v sudo >/dev/null 2>&1 || die "sudo not found: cannot run PR tests as $user"
u() { sudo -n -u "$user" "$@"; }
[ "$(u env -i PATH="$SAFE_PATH" bash -c 'echo ok' 2>/dev/null)" = ok ] || die "sudo -n -u $user is not available (passwordless sudo to the PR-test user is required)"

# ---- isolation self-test, BEFORE anything of the PR runs ----
probe="${SM_PR_TEST_PROBE:-169.254.169.254:80}"
# a TCP connect that never succeeds must report BLOCKED within ~3s; any other output (CONNECTED, nothing) aborts
got="$(u env -i PATH="$SAFE_PATH" bash -c '
  ( exec 3<>"/dev/tcp/${1%:*}/${1##*:}" ) >/dev/null 2>&1 & p=$!
  ( sleep 3; kill "$p" 2>/dev/null ) >/dev/null 2>&1 & w=$!
  if wait "$p" 2>/dev/null; then echo CONNECTED; else echo BLOCKED; fi; kill "$w" 2>/dev/null; exit 0' _ "$probe" 2>/dev/null)" || got=""
[ "$got" = BLOCKED ] || die "isolation self-test failed: $user can reach $probe (metadata server) or the probe did not run: '$got'"
for p in "$SM_TOOLS_DIR" "$RUNNER_TEMP" "$ws"; do
  got="$(u env -i PATH="$SAFE_PATH" bash -c 'if test -w "$1"; then echo WRITABLE; else echo NO; fi' _ "$p" 2>/dev/null)" || got=""
  [ "$got" = NO ] || die "isolation self-test failed: $user can write $p (or the check did not run: '$got')"
done

# ---- run ----
armed=0; clean_failed=0
cleanup() {
  [ "$armed" = 1 ] || return 0; armed=0
  local dead=0
  for _ in $(seq 1 25); do
    u pkill -KILL -u "$user" >/dev/null 2>&1 || true
    if ! u pgrep -u "$user" >/dev/null 2>&1; then dead=1; break; fi
    sleep 0.2
  done
  [ "$dead" = 1 ] || { echo "run-pr-tests: could not kill every process of $user" >&2; clean_failed=1; }
  u env -i PATH="$SAFE_PATH" bash -c 'chmod -R u+rwX "$1" 2>/dev/null; rm -rf "$1"' _ "$work" >/dev/null 2>&1 || clean_failed=1
}
trap cleanup EXIT; trap 'exit 143' INT TERM
armed=1
u env -i PATH="$SAFE_PATH" bash -c 'chmod -R u+rwX "$1" 2>/dev/null; rm -rf "$1"; mkdir -p -m 700 "$1"' _ "$work" || die "cannot prepare $work"
# symlinks are stored as links by tar and only ever extracted (as the unprivileged user), never followed by us
tar -C "$ws" -cf - . | u tar -xf - -C "$work" || die "copying the workspace into $work failed"
set +e
u -H env -i HOME="$home" PATH="$SAFE_PATH" LANG=C.UTF-8 CI=true TERM=dumb bash -o pipefail -c "cd $work && $cmd" 2>&1 | tee "$log"
rc=${PIPESTATUS[0]}
set -e
cleanup
[ "$clean_failed" = 0 ] || rc=2
exit "$rc"
