#!/usr/bin/env bash
# verify-gate.sh -- pre-integration gate for the maker/checker loop.
#   #3 state-reconciliation: don't trust the maker's "done" -- re-derive ground truth from the worktree.
#   #2 exact-SHA gate:       refuse if the head moved since the checker's verdict (stale approval).
# Run this BEFORE the supervisor integrates/merges a maker's branch. Fail-closed: reports EVERY failing
# condition and exits non-zero unless all pass (mirrors fm-pr-merge.sh reporting every blocker).
#
#   verify-gate.sh --worktree PATH --base REF --checked-sha FULL_SHA [--test "pytest -q"] [--allow PATH_OR_GLOB]...
#     --allow (repeatable) or $SM_ALLOWED_PATHS (newline-separated; used only when no --allow is given)
#     enables a scope-drift check (bin/scope-drift.py): every changed path incl. untracked/deleted must
#     match a declared file/glob; drift or an unreadable git state REFUSES. Without it, scope is
#     reported "scope-unchecked". The list is an advisory declaration, NOT an OS sandbox.
#   verify-gate.sh --selfcheck
set -euo pipefail

GATE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
worktree="" base="main" checked_sha="" test_cmd="" selfcheck=0
allow_paths=()
while [ $# -gt 0 ]; do
  case "$1" in
    --worktree) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; worktree="$2"; shift 2;;
    --base) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; base="$2"; shift 2;;
    --checked-sha) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; checked_sha="$2"; shift 2;;
    --test) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; test_cmd="$2"; shift 2;;
    --allow) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; allow_paths+=("$2"); shift 2;;
    --selfcheck) selfcheck=1; shift;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
case "${SM_TEAM_MODE:-}" in 0|1|'') ;; *) echo "invalid SM_TEAM_MODE: $SM_TEAM_MODE (want 0 or 1)" >&2; exit 2;; esac

# _wt_status <wt> -> sets ST (porcelain text) and returns git's own exit status. An unreadable status
# (corrupt index, git failure) must REFUSE -- it must never collapse into an empty string == "clean".
_wt_status() { ST="$(git -C "$1" status --porcelain 2>&1)" || return $?; }

# _inprogress <wt> -> prints names of in-progress git operations (merge/rebase/cherry-pick/revert/bisect),
# returns 2 if the git dir cannot be resolved (caller refuses: unknown, not "none in progress").
_inprogress() {
  local wt="$1" n p found=()
  for n in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD REBASE_HEAD BISECT_LOG rebase-merge rebase-apply sequencer; do
    p="$(git -C "$wt" rev-parse --git-path "$n" 2>/dev/null)" || return 2
    [ -n "$p" ] || return 2
    case "$p" in /*) ;; *) p="$wt/$p";; esac
    { [ -e "$p" ] || [ -L "$p" ]; } && found+=("$n")
  done
  [ "${#found[@]}" -eq 0 ] || printf '%s ' "${found[@]}"
  return 0
}

gate() {  # gate <worktree> <base> <checked_sha> <test_cmd> [allow...] ; prints PASS/REFUSE, returns 0 only if clean
  local wt="$1" base="$2" checked="$3" tcmd="$4"; shift 4
  local -a allow=("$@") fail=()
  if ! git -C "$wt" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "REFUSE: $wt is not a git worktree"; return 1
  fi
  # #3a: working tree must be clean (no uncommitted maker work, incl. untracked). A status READ ERROR is
  # its own refusal (unknown), never treated as clean.
  local ST="" src=0
  _wt_status "$wt" || src=$?
  if [ "$src" -ne 0 ]; then fail+=("cannot read working-tree status (git exit $src): ${ST%%$'\n'*} -- unknown, refusing")
  elif [ -n "$ST" ]; then fail+=("working tree is dirty (uncommitted/untracked/unmerged changes)"); fi
  # no merge/rebase/cherry-pick/revert/bisect left half-done
  local ip="" irc=0
  ip="$(_inprogress "$wt")" || irc=$?
  if [ "$irc" -ne 0 ]; then fail+=("cannot determine in-progress git operations -- unknown, refusing")
  elif [ -n "$ip" ]; then fail+=("git operation in progress: ${ip% }"); fi
  # base must resolve
  local base_sha=""; base_sha="$(git -C "$wt" rev-parse --verify "${base}^{commit}" 2>/dev/null)" || base_sha=""
  [ -n "$base_sha" ] || fail+=("base ref '$base' does not resolve")
  local head=""; head="$(git -C "$wt" rev-parse --verify 'HEAD^{commit}' 2>/dev/null)" || head=""
  if [ -z "$head" ]; then
    fail+=("HEAD does not resolve to a commit (unborn/corrupt) -- nothing committed to ship")
    printf 'REFUSE:\n'; printf '  - %s\n' "${fail[@]}"; return 1
  fi
  # #3b: maker actually produced a COMMITTED change vs base. diff --quiet: 0=same, 1=differs, else=error
  # (error => unknown => refuse; it must not be read as "non-empty").
  if [ -n "$base_sha" ]; then
    local drc=0; git -C "$wt" diff --quiet "$base_sha".."$head" >/dev/null 2>&1 || drc=$?
    if [ "$drc" -eq 0 ]; then fail+=("no changes vs base (maker produced an empty diff)")
    elif [ "$drc" -ne 1 ]; then fail+=("cannot diff vs base (git exit $drc) -- unknown, refusing"); fi
  fi
  # #2: exact-SHA gate -- the reviewed SHA must be a FULL commit hash equal to the head we ship. Refs,
  # abbreviations and prefixes are refused so "reviewed" always means one concrete committed object.
  if [ -n "$checked" ]; then
    if ! [[ "$checked" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]; then
      fail+=("--checked-sha must be a full lowercase commit SHA, got '$checked'")
    elif [ "$checked" != "$head" ]; then
      fail+=("head moved since checker verdict: checked=$checked now=$head (RE-RUN THE CHECKER)")
    fi
  fi
  # Scope is authored work since the common ancestor, not new upstream files absent from this
  # branch. The standalone helper remains an endpoint comparison to its explicit --base.
  if [ "${#allow[@]}" -gt 0 ] && [ -n "$base_sha" ]; then
    local -a aargs=(); local a scope_base=""
    scope_base="$(git -C "$wt" merge-base "$base_sha" "$head" 2>/dev/null)" || scope_base=""
    for a in "${allow[@]}"; do aargs+=(--allow "$a"); done
    local sout src2=0
    if [ -z "$scope_base" ]; then
      sout="UNKNOWN: cannot resolve scope fork point"; src2=2
    else
      sout="$(python3 "$GATE_DIR/scope-drift.py" --worktree "$wt" --base "$scope_base" "${aargs[@]}" 2>&1)" || src2=$?
    fi
    case "$src2" in
      0) ;;
      1) fail+=("scope drift: $(printf '%s\n' "$sout" | grep '^DRIFT:' | sed 's/^DRIFT: *//; s/ (.*//' | paste -sd, -)");;
      *) fail+=("scope check UNKNOWN (exit $src2) -- not a pass: $(printf '%s\n' "$sout" | grep -m1 '^UNKNOWN:\|^need\|--allow')");;
    esac
  fi
  # #3c: re-run the test against the current head. --test is a TRUSTED, supervisor-supplied command by
  # design (it's "run this test"); run it via `bash -c`. THEN re-read HEAD: if the test moved it (e.g. it
  # committed), the exact-SHA approval is now stale -> refuse (finding #10).
  if [ -n "$tcmd" ]; then
    ( cd "$wt" && bash -c "$tcmd" ) >/dev/null 2>&1 || fail+=("test failed against current head: $tcmd")
    local head_after; head_after="$(git -C "$wt" rev-parse --verify 'HEAD^{commit}' 2>/dev/null)" || head_after="?"
    [ "$head_after" = "$head" ] || fail+=("--test moved HEAD ($head -> $head_after) — approval is stale (RE-RUN THE CHECKER)")
    # finding #4: a test that writes non-ignored artifacts leaves the tree dirty; don't report PASS: clean.
    local ST2="" s2rc=0; _wt_status "$wt" && ST2="$ST" || s2rc=$?
    if [ "$s2rc" -ne 0 ]; then fail+=("cannot read working-tree status after --test -- unknown, refusing")
    elif [ -n "$ST2" ]; then fail+=("--test left the worktree dirty (uncommitted artifacts) — gitignore them or clean up"); fi
  fi
  if [ "${#fail[@]}" -eq 0 ]; then
    local sc="scope-unchecked"; [ "${#allow[@]}" -gt 0 ] && sc="scope-ok"
    echo "PASS: head=$head clean, non-empty vs $base, checker-current, $sc${tcmd:+, tests green}"
    return 0
  fi
  printf 'REFUSE:\n'; printf '  - %s\n' "${fail[@]}"; return 1
}

if [ "$selfcheck" -eq 1 ]; then
  tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
  git -C "$tmp" init -q -b main
  git -C "$tmp" config user.email t@t; git -C "$tmp" config user.name t
  echo a > "$tmp/f"; git -C "$tmp" add -A; git -C "$tmp" commit -qm c1
  git -C "$tmp" checkout -qb feat; echo b >> "$tmp/f"; git -C "$tmp" commit -qam c2
  head2="$(git -C "$tmp" rev-parse HEAD)"
  gate "$tmp" main "$head2" "true" >/dev/null       && echo "selfcheck: clean+matching -> PASS ok"      || { echo "selfcheck FAIL: should have passed"; exit 1; }
  echo c >> "$tmp/f"; git -C "$tmp" commit -qam c3   # head moves -> stale checked-sha
  gate "$tmp" main "$head2" "true" >/dev/null        && { echo "selfcheck FAIL: stale sha should refuse"; exit 1; } || echo "selfcheck: stale-sha -> REFUSE ok"
  echo dirty >> "$tmp/f"                              # dirty tree
  gate "$tmp" main "" "true" >/dev/null              && { echo "selfcheck FAIL: dirty should refuse"; exit 1; } || echo "selfcheck: dirty-tree -> REFUSE ok"
  echo "selfcheck: ok"; exit 0
fi

[ -n "$worktree" ] || { echo "need --worktree PATH (or --selfcheck)" >&2; exit 2; }
# finding #4: the exact-SHA guarantee is only real if a checked SHA is supplied — fail closed if omitted.
[ -n "$checked_sha" ] || { echo "need --checked-sha (the exact commit the checker reviewed); refusing to gate without it" >&2; exit 2; }
if [ "${#allow_paths[@]}" -eq 0 ] && [ -n "${SM_ALLOWED_PATHS:-}" ]; then
  while IFS= read -r _l; do [ -n "${_l// }" ] && allow_paths+=("$_l"); done <<< "$SM_ALLOWED_PATHS"
fi
if [ "${SM_TEAM_MODE:-}" = 1 ] && [ "${#allow_paths[@]}" -eq 0 ]; then
  echo "need --allow PATH_OR_GLOB or SM_ALLOWED_PATHS: declared scope is required in team mode" >&2; exit 2
fi
gate "$worktree" "$base" "$checked_sha" "$test_cmd" ${allow_paths[@]+"${allow_paths[@]}"}
