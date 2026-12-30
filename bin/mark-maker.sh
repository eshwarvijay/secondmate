#!/usr/bin/env bash
# mark-maker.sh -- the ONE shared call that marks a git worktree as a secondmate maker session so
# scope-guard.py's PreToolUse hook activates in it. Called by new-worktree.sh, herdr-pane.sh spawn, and
# manually after `herdr worktree create` (see SKILL.md step 2) -- every maker-launch path funnels through
# here so the marking logic can't drift out of sync across call sites.
#
#   mark-maker.sh [--cwd DIR]
#   mark-maker.sh --selfcheck
#
# Writes the activation marker OUTSIDE the worktree entirely (default ~/.secondmate-markers, override
# with SM_MARKER_ROOT), keyed by the worktree's realpath via `scope-guard.py markerpath`. Living outside
# the worktree means scope-guard.py's own path-confinement (Bash/Read/Edit/Write/NotebookEdit) already
# denies the marked session from writing or deleting its own marker -- no env var or other in-process
# state needed, and unlike an env var this is a real file that survives every fresh PreToolUse subprocess.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_git() {
  env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE GIT_TERMINAL_PROMPT=0 \
    git -c core.fsmonitor=false -c core.hooksPath=/dev/null "$@"
}

if [ "${1:-}" = "--selfcheck" ]; then
  unset SM_FUNES_MEMORY
  t="$(mktemp -d)"; export FUNES_HOME="$t/fhome"; git init -q -b main "$t/proj" >/dev/null
  git -C "$t/proj" config user.email a@a; git -C "$t/proj" config user.name a
  echo x > "$t/proj/f"; git -C "$t/proj" add -A; git -C "$t/proj" commit -qm init
  git -C "$t/proj" worktree add -q -b feat "$t/wt" main
  fails=0
  rc=0; SM_MARKER_ROOT="$t/markers" "$0" --cwd "$t/wt" >/dev/null 2>&1 || rc=$?
  [ "$rc" = 0 ] || { echo "FAIL: mark-maker exit $rc"; fails=1; }
  root="$(cd "$t/wt" && pwd -P)"
  marker="$(SM_MARKER_ROOT="$t/markers" python3 "$SCRIPT_DIR/scope-guard.py" markerpath "$root")"
  [ -f "$marker" ] || { echo "FAIL: marker not created at $marker"; fails=1; }
  case "$marker" in "$root"/*) echo "FAIL: marker lives inside the worktree ($marker)"; fails=1;; esac

  # Finding #2 (round 3): refuse to mark the PRIMARY checkout, not just linked worktrees.
  rc=0; SM_MARKER_ROOT="$t/markers" "$0" --cwd "$t/proj" >/dev/null 2>&1 || rc=$?
  [ "$rc" != 0 ] || { echo "FAIL: primary checkout was marked (rc=$rc, expected nonzero refusal)"; fails=1; }
  proj_root="$(cd "$t/proj" && pwd -P)"
  proj_marker="$(SM_MARKER_ROOT="$t/markers" python3 "$SCRIPT_DIR/scope-guard.py" markerpath "$proj_root")"
  [ -f "$proj_marker" ] && { echo "FAIL: marker file was created for the primary checkout ($proj_marker)"; fails=1; }

  # Invalid SM_FUNES_MEMORY fails closed exit 2 before any git call.
  mkdir -p "$t/badgit"
  cat > "$t/badgit/git" <<EOF
#!/bin/sh
echo "git called" > "$t/git.called"
exit 99
EOF
  chmod +x "$t/badgit/git"
  rc=0; PATH="$t/badgit:$PATH" SM_FUNES_MEMORY=bogus SM_MARKER_ROOT="$t/markers" "$0" --cwd "$t/wt" >/dev/null 2>&1 || rc=$?
  [ "$rc" = 2 ] && [ ! -e "$t/git.called" ] || { echo "FAIL: invalid SM_FUNES_MEMORY rc=$rc or git ran"; fails=1; }

  # SM_FUNES_MEMORY!=0 silently no-ops on funes v1.17.0 (record-worktree --help exits 2), calls record-worktree on v1.18+ even when unset, and skips when SM_FUNES_MEMORY=0.
  mkdir -p "$t/f117" "$t/f118"
  cat > "$t/f117/funes" <<'EOF'
#!/bin/sh
exit 2
EOF
  cat > "$t/f118/funes" <<EOF
#!/bin/sh
if [ "\$1" = "config" ] && [ "\$2" = "record-worktree" ] && [ "\$3" = "--help" ]; then exit 0; fi
if [ "\$1" = "config" ] && [ "\$2" = "record-worktree" ]; then echo "\$*" > "$t/rw.called"; exit 0; fi
exit 1
EOF
  chmod +x "$t/f117/funes" "$t/f118/funes"
  rc=0; SM_FUNES_MEMORY=1 SM_FUNES_INSTALL_DIR="$t/f117" PATH="$t/f117:$PATH" SM_MARKER_ROOT="$t/markers" "$0" --cwd "$t/wt" >/dev/null 2>&1 || rc=$?
  [ "$rc" = 0 ] && [ ! -e "$t/rw.called" ] || { echo "FAIL: v1.17.0 record-worktree no-op failed (rc=$rc)"; fails=1; }
  rc=0; SM_FUNES_MEMORY=0 SM_FUNES_INSTALL_DIR="$t/f118" PATH="$t/f118:$PATH" SM_MARKER_ROOT="$t/markers" "$0" --cwd "$t/wt" >/dev/null 2>&1 || rc=$?
  [ "$rc" = 0 ] && [ ! -e "$t/rw.called" ] || { echo "FAIL: SM_FUNES_MEMORY=0 did not suppress record-worktree (rc=$rc)"; fails=1; }
  rc=0; SM_FUNES_INSTALL_DIR="$t/f118" PATH="$t/f118:$PATH" SM_MARKER_ROOT="$t/markers" "$0" --cwd "$t/wt" >/dev/null 2>&1 || rc=$?
  [ "$rc" = 0 ] && [ -f "$t/rw.called" ] || { echo "FAIL: unset SM_FUNES_MEMORY v1.18+ record-worktree not called (rc=$rc)"; fails=1; }

  rm -rf "$t"; [ "$fails" = 0 ] && echo ok; exit "$fails"
fi

case "${SM_FUNES_MEMORY:-}" in
  ""|0|1) ;;
  *) echo "mark-maker: invalid SM_FUNES_MEMORY='${SM_FUNES_MEMORY}'; want 0 or 1" >&2; exit 2 ;;
esac

cwd="${PWD}"
while [ $# -gt 0 ]; do case "$1" in
  --cwd) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; cwd="$2"; shift 2;;
  *) echo "unknown arg: $1" >&2; exit 2;;
esac; done

_git -C "$cwd" rev-parse --is-inside-work-tree >/dev/null 2>&1 || { echo "not a git worktree: $cwd" >&2; exit 1; }

# finding #2 (round 3): refuse to mark the PRIMARY checkout -- only an isolated linked worktree may be
# marked as a maker session. A linked worktree's --git-dir lives under the primary repo's
# --git-common-dir/worktrees/<name>/; the primary checkout's --git-dir IS its --git-common-dir. Different
# -> linked worktree, safe to mark. Equal -> this IS the primary checkout, fail loudly instead of
# silently scope-guarding the supervisor's own session.
git_dir="$(_git -C "$cwd" rev-parse --git-dir)"; [[ "$git_dir" = /* ]] || git_dir="$cwd/$git_dir"
common_dir="$(_git -C "$cwd" rev-parse --git-common-dir)"; [[ "$common_dir" = /* ]] || common_dir="$cwd/$common_dir"
git_dir="$(cd "$git_dir" && pwd -P)"
common_dir="$(cd "$common_dir" && pwd -P)"
if [ "$git_dir" = "$common_dir" ]; then
  echo "refusing to mark the primary checkout as a maker session: $cwd is not an isolated linked worktree" >&2
  exit 1
fi

root="$(_git -C "$cwd" rev-parse --show-toplevel)" || { echo "git rev-parse --show-toplevel failed" >&2; exit 1; }
root="$(cd "$root" && pwd -P)"  # physical/realpath -- must match scope-guard.py's os.path.realpath

# Keep local maker scratch state (<wt>/.secondmate/round-state.md, feature-list.json, deferred.md)
# invisible to git status in target repos whose tracked .gitignore does not list .secondmate/,
# without touching any tracked file in the target repository.
if [ ! -L "$common_dir/info" ] && [ ! -L "$common_dir/info/exclude" ]; then
  mkdir -p "$common_dir/info"
  if ! grep -qxF '/.secondmate/' "$common_dir/info/exclude" 2>/dev/null; then
    printf '\n/.secondmate/\n' >> "$common_dir/info/exclude"
  fi
fi

marker="$(python3 "$SCRIPT_DIR/scope-guard.py" markerpath "$root")"
mkdir -p "$(dirname "$marker")"
printf 'root=%s\n' "$root" > "$marker"
echo "marked: $root -> $marker"

# Opportunistically record the linked worktree lease in funes (v1.18.0+) whenever SM_FUNES_MEMORY != 0; <10ms silent no-op on v1.17.0.
if [ "${SM_FUNES_MEMORY:-}" != "0" ]; then
  funes_bin=""
  for cand in "${SM_FUNES_INSTALL_DIR:-$HOME/.local/bin}/funes" "$(command -v funes 2>/dev/null || true)"; do
    if [ -n "$cand" ] && [ -f "$cand" ] && [ -x "$cand" ]; then
      funes_bin="$cand"
      break
    fi
  done
  if [ -n "$funes_bin" ] && "$funes_bin" config record-worktree --help >/dev/null 2>&1; then
    rw_args=(config record-worktree "$root")
    if [ "$(basename "$common_dir")" = ".git" ] && [ -d "$(dirname "$common_dir")" ]; then
      primary_checkout="$(cd "$(dirname "$common_dir")" && pwd -P)"
      rw_args+=(--from-checkout "$primary_checkout")
    fi
    "$funes_bin" "${rw_args[@]}" >/dev/null 2>&1 \
      || echo "mark-maker: warning: funes config record-worktree failed for $root" >&2
  fi
fi

