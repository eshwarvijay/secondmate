#!/usr/bin/env bash
# Fail closed unless SM_TOOLS_DIR is the pristine, pinned Secondmate tools checkout: a git tree at exactly SM_TOOLS_SHA
# with nothing modified, untracked or ignored (a planted json.py, a __pycache__, an edited script all show up).
# Run right before the reviewer, before the render step and before the Jira pass comment. Exit 1 = tampered/unverifiable.
set -euo pipefail
die() { echo "verify-tools-integrity: $*" >&2; exit 1; }

if [ "${1:-}" = "--selfcheck" ]; then
  fails=0; t="$(mktemp -d)"; trap 'rm -rf "$t"' EXIT
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  g() { git -C "$t/tools" -c user.name=t -c user.email=t@t "$@"; }
  mkdir "$t/tools"; g init -q; echo 'echo ok' > "$t/tools/run.sh"; g add run.sh; g commit -qm c
  sha="$(g rev-parse HEAD)"
  chk() { SM_TOOLS_DIR="$t/tools" SM_TOOLS_SHA="$sha" "$here/verify-tools-integrity.sh" >/dev/null 2>&1; }
  chk || { echo "FAIL: pristine tree rejected"; fails=1; }
  echo 'echo pwned' > "$t/tools/run.sh"; chk && { echo "FAIL: modified file accepted"; fails=1; }
  g checkout -q run.sh; chk || { echo "FAIL: restored tree rejected"; fails=1; }
  touch "$t/tools/json.py"; chk && { echo "FAIL: planted untracked file accepted"; fails=1; }
  rm "$t/tools/json.py"; printf '*.pyc\n' > "$t/tools/.git/info/exclude"; touch "$t/tools/x.pyc"; chk && { echo "FAIL: ignored file accepted"; fails=1; }
  rm "$t/tools/x.pyc"
  SM_TOOLS_DIR="$t/tools" SM_TOOLS_SHA="$(printf 1%.0s {1..40})" "$here/verify-tools-integrity.sh" >/dev/null 2>&1 && { echo "FAIL: wrong sha accepted"; fails=1; }
  SM_TOOLS_DIR="$t/tools" "$here/verify-tools-integrity.sh" >/dev/null 2>&1 && { echo "FAIL: missing SM_TOOLS_SHA accepted"; fails=1; }
  env -u SM_TOOLS_DIR SM_TOOLS_SHA="$sha" "$here/verify-tools-integrity.sh" >/dev/null 2>&1 && { echo "FAIL: missing SM_TOOLS_DIR accepted"; fails=1; }
  ln -s tools "$t/link"; SM_TOOLS_DIR="$t/link" SM_TOOLS_SHA="$sha" "$here/verify-tools-integrity.sh" >/dev/null 2>&1 && { echo "FAIL: symlinked dir accepted"; fails=1; }
  [ "$fails" = 0 ] && echo "verify-tools-integrity selfcheck OK" && exit 0; exit 1
fi

: "${SM_TOOLS_DIR:?SM_TOOLS_DIR is not set}" "${SM_TOOLS_SHA:?SM_TOOLS_SHA is not set}"
printf '%s' "$SM_TOOLS_SHA" | grep -Eq '^[0-9a-f]{40}([0-9a-f]{24})?$' || die "SM_TOOLS_SHA is not a full commit sha"
case "$SM_TOOLS_DIR" in /*) ;; *) die "SM_TOOLS_DIR must be absolute" ;; esac
[ -d "$SM_TOOLS_DIR" ] && [ ! -L "$SM_TOOLS_DIR" ] && [ -d "$SM_TOOLS_DIR/.git" ] && [ ! -L "$SM_TOOLS_DIR/.git" ] || die "$SM_TOOLS_DIR is not a plain git checkout"
# -c: a tampered .git/config must not make this check run a command (fsmonitor/hooks); no index refresh writes.
export GIT_OPTIONAL_LOCKS=0
g() { git -C "$SM_TOOLS_DIR" -c core.fsmonitor=false -c core.hooksPath=/dev/null "$@"; }
head="$(g rev-parse HEAD)" || die "cannot read HEAD"
[ "$head" = "$SM_TOOLS_SHA" ] || die "HEAD is $head, expected $SM_TOOLS_SHA"
dirty="$(g status --porcelain --ignored)" || die "git status failed"
[ -z "$dirty" ] || die "tools tree is not clean: $(printf '%s' "$dirty" | head -5 | tr '\n' ';')"
echo "tools integrity OK at $head"
