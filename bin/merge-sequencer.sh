#!/usr/bin/env bash
# merge-sequencer.sh -- serialize concurrent merges to main/base from multiple independent
# sub-agent-supervisors, each finishing their own task's maker/checker/gate loop in their own
# worktree/branch around the same time. Ensures each merge is validated FRESH right before it lands.
#
# The freshness guarantee comes entirely from re-invoking bin/verify-gate.sh (unmodified, called
# exactly as it already exists) INSIDE the lock, immediately before the actual git merge. verify-gate.sh's
# own `git rev-parse --verify "${base}^{commit}"` is executed at call time, which is already fresh for
# this repo's real topology: one local .git shared by the primary checkout and every worktree via
# `git worktree`. The lock's job is efficiency/ordering/clean-failure UX, not correctness.
#
#   merge-sequencer.sh --repo PATH --worktree PATH --branch NAME --base main --checked-sha SHA \
#     [--test CMD] [--message MSG] [--wait-timeout SECONDS] [--allow PATTERN]...
#     [--via-pr --hold-id ID [--summary TEXT] [--pr-timeout SECONDS] [--audit-followup]] [--direct]
#   merge-sequencer.sh --selfcheck
#
# Lock:   ${SM_LOOP_STATE:-<repo>/.secondmate}/merge-sequencer.lock (mkdir-based singleton; anchored to
#         --repo by DEFAULT, not to the calling process's own ambient CWD -- every invocation targeting the
#         same --repo must resolve to the same lock regardless of which worktree/directory it happens to be
#         run from (the real invocation pattern: a sub-agent-supervisor's natural CWD is its OWN worktree).
#         A different path from bin/caffeinate-guard.sh's own lock -- SM_CAFFEINATE_ROOT/guard.pid +
#         .start.lock -- by design.
# Ledger: ${SM_MERGE_LEDGER:-<repo>/audit/merge-ledger.jsonl} -- same --repo-anchoring rationale as the lock.
#         One JSONL record per ATTEMPT (durable, not ephemeral .secondmate/ state), matching
#         bin/log-round.sh's audit/metrics.jsonl precedent.
#
# Exit codes: 0 success | 1 gate refusal (verify-gate.sh REFUSE, or --branch does not resolve to the exact
#             reviewed --checked-sha -- BRANCH_MISMATCH) | 2 usage error / precondition failure (never
#             logged to the ledger -- includes $repo already having an in-progress merge or dirty state
#             this invocation did not create; ledger-ONLY dirt is tolerated unless SM_STRICT_CLEAN=1, see
#             "Ledger-only dirt" below) | 3 THIS invocation's own 'git merge' failing -- either a
#             real content conflict (MERGE_CONFLICT, 'git ls-files -u' non-empty) or a rejection with no
#             actual conflict, e.g. a pre-merge-commit policy hook (MERGE_REJECTED, 'git ls-files -u'
#             empty) -- both abort cleanly and leave $repo unchanged | 4 push failed (local merge already
#             landed) | 5 lock timeout | 6 --preflight-only conflict detected | 7 --preflight-only
#             unsupported/inconclusive (git doesn't support --write-tree, or another error) | 8
#             --preflight-only clean (no conflict detected).
#             --preflight-only (6-8) is a READ-ONLY CHECK OF $repo's WORKING TREE, INDEX,
#             HEAD/BRANCH REFS, LOCK, AND LEDGER SPECIFICALLY -- it never touches any of those five
#             things, on any exit path. It is NOT read-only with respect to $repo's git internals
#             in general: it runs a normal 'git fetch' of --base (which, like any fetch, writes
#             .git/FETCH_HEAD, updates refs/remotes/origin/<base>, and downloads any new objects)
#             and a 'git merge-tree --write-tree' conflict check (which writes the computed
#             merge-result tree, and any conflict blobs, into the object database as an
#             unreachable, git-gc'able dangling object -- the git-recommended, exit-code-reliable
#             way to check for a conflict; the only alternative, the legacy 3-arg 'git merge-tree'
#             without --write-tree, writes nothing but requires parsing unstructured text output
#             instead of a clean 0/1 exit code). Both are the ordinary, unavoidable footprint of
#             doing this check via git's own supported mechanisms, not a growing exceptions list.
#             Note: exit codes 6-8 are ONLY for --preflight-only and never occur in normal merge+push flow.
#             Existing exit codes (0-5) are unchanged and have identical semantics to today.
#             PR mode (--via-pr, below) adds 9-12 and reuses 1/2/3/5: 9 push / PR-create / gh failure (network, auth,
#             no remote) | 10 a required check failed (nothing merged) | 11 checks still pending at --pr-timeout (no
#             merge, PR left open, the next run adopts it) | 12 GitHub refused or the PR cannot be safely merged or
#             adopted (branch protection / required review, BEHIND/DIRTY/BLOCKED, merge commits disallowed, head
#             moved, stale remote branch). 1 also covers HOLD_MISMATCH; 2 also covers missing/unusable gh, missing
#             --hold-id and foreign unpushed commits on the base (never logged); 3 is MERGE_CONFLICT/MERGE_REJECTED
#             from the throwaway-worktree merge.
#
# PR mode: --via-pr (or SM_MERGE_VIA_PR=1, or `git config --bool secondmate.mergeViaPr true` in --repo) merges THROUGH A
# GITHUB PULL REQUEST instead of `git push origin <base>`; --direct (or SM_MERGE_VIA_PR=0) forces the legacy push, and with
# none of them set everything is the legacy path byte-for-byte (no gh call at all). Extra options: --hold-id ID (REQUIRED,
# [a-zA-Z0-9_-]{1,64}), --summary TEXT (<=500 chars, control chars stripped, goes only into the PR body file), --pr-timeout
# SECONDS (default 1800 / SM_PR_TIMEOUT), --audit-followup (or SM_MERGE_VIA_PR_AUDIT=1), env SM_PR_POLL_INTERVAL (20),
# SM_PR_MERGE_METHOD (merge; squash|rebase break the exact-sha lineage). Combinable with SM_STRICT_CLEAN=1 (strict only
# affects the clean check) and --preflight-only (stays read-only, no gh). Needs gh on PATH + authenticated and an origin on
# github.com (HOST must be exactly github.com in https/ssh/scp-like form; no bypass hook), else exit 2 before ANY side effect. The lock is held for the WHOLE PR lifecycle (serializes PR merges: two PRs
# appending to the same append-only ledger jsonl would conflict textually) -- waiters should raise --wait-timeout.
#   After the lock: bin/hold.py check-merge (answered hold bound to the exact --checked-sha, else HOLD_MISMATCH exit 1; with
#   SM_HOLD_DELTA_EQUIVALENCE=1 a delta-equivalent tip is accepted (legacy mode only) -- see hold.py; PR mode passes --repo/--base/--branch to
#   check-merge), the early audit commit, verify-gate, BRANCH_MISMATCH / MERGE_HEAD / dirty checks -- all as in direct mode.
#   Then: only ledger-only audit commits (any subject starting with 'audit: ledgers', still single-parent, tolerated paths
#   only) may be local-only on the base (else exit 2) -> adopt/refuse an existing sm-pr/<task> PR -> build P in a THROWAWAY
#   detached worktree based on origin/<base> (never the primary checkout): local ledger-only commits on <base> are carried in
#   first (a plain fast-forward when local is merely ahead, a merge when both sides have commits; a conflict is resolved only
#   for pure-append ledgers (metrics, merge-ledger, lens-coverage, decisions.jsonl) by keeping origin's lines then the local
#   appended lines; any other conflict refuses with DIVERGED, MERGE_CONFLICT, exit 3, nothing pushed), then `git merge --no-ff
#   <checked-sha>` (removed on every exit path; the primary checkout and its dirty ledgers are never touched, and after
#   GitHub merges P with a merge commit the primary fast-forwards to it) -> plain push of P to NEW branch sm-pr/<task> ->
#   gh pr create (argv + --body-file only) -> read-only
#   protection / merge-method check -> bounded wait for REQUIRED checks -> `gh pr merge N --merge --match-head-commit P`
#   (never --admin/--auto/--delete-branch; reviews and protection are never bypassed) -> delete the remote branch, fetch,
#   `merge --ff-only origin/<base>` (a refusal only prints a NOTE with the manual command; nothing is reset/stashed) ->
#   SUCCESS record with extra fields via=pr, pr=N. Entries written to the ledgers BEFORE the call ride this task's PR (the
#   early audit commit); the SUCCESS line (and later lines) stay dirt for the next PR unless --audit-followup opens ONE
#   extra audit-only PR (sm-pr/audit-<task>) through the same cycle function. In every PR-mode failure the base has not
#   advanced beyond the early audit commit, nothing was pushed to <base>, and the worktree/temp files are removed.
#
# Merge queue (opt-in, PR path only): SM_MERGE_QUEUE=1 enqueues via bin/merge-queue.py (`gh pr merge N --match-head-commit P`, no
# method/--auto/--admin flag) instead of the legacy check-wait/BEHIND gate; BEHIND is fine (GitHub tests the combined candidate),
# DIRTY/missing queue/non-MERGE method/head or base mismatch refuse. SUCCESS only after the PR is OBSERVED MERGED with a valid
# mergeCommit (exit 9 state unknown | 10 removed/closed | 11 --pr-timeout, PR left queued | 12 refused). SM_TEAM_MODE=1 requires
# --via-pr and the queue (SM_MERGE_QUEUE=0 refused, exit 2). Env SM_QUEUE_GRACE (60s) bounds waiting for a vanished entry.
#
# Ledger-only dirt (default; SM_STRICT_CLEAN=1 restores the OLD strict behavior EXACTLY -- no early commit,
# no tolerance, same message and exit 2): parallel supervisors' tool-owned ledger writers dirty the primary
# checkout, which used to make the clean-state check below refuse (exit 2). Via bin/ledger-lock.py:
#   1. Inside the lock, BEFORE the verify-gate runs, ledger-ONLY dirt is committed by explicit path in one
#      commit "audit: ledgers right before <task> merge" (<task> = --branch minus a leading "sm/"; a later
#      invocation for the same task is "... (retry N)", N = prior such commits among the last 500 on HEAD).
#      Mixed dirt (any non-ledger entry) commits NOTHING here; the authoritative check below still refuses it.
#      A failing audit commit only prints a WARNING. A gate refusal after this commit still exits 1 as before
#      (the audit commit stays; it is plain ledger history).
#   2. The authoritative dirty check (after the gate and the MERGE_HEAD check) is unchanged EXCEPT: if the
#      remaining dirt is ledger-only (it appeared DURING the gate, e.g. another supervisor logged a round) a
#      NOTE names the paths and the merge PROCEEDS without committing, stashing or discarding them -- they stay
#      uncommitted in the working tree, every line intact, for the next merge (or a hand commit). If the
#      branch itself touches such a dirty file, git refuses the merge -> the usual MERGE_REJECTED path
#      (exit 3, repo unchanged).
#   3. Nothing is committed after the push (it would leave an unpushed local commit).
# Tolerated: audit/metrics.jsonl, audit/merge-ledger.jsonl, audit/lens-coverage.jsonl, decisions.jsonl
# (pure appends only -- HEAD's bytes must be an exact prefix, every new line valid JSON), audit/INDEX.md,
# NEW audit/flow/*.md, audit/decision/*.md, audit/reviews/*.json, and "<those>.lock" siblings (never
# committed). Deleted/renamed/rewritten/truncated/symlinked/torn ledgers are refused as before. The exact
# path of this script's own lock dir stays excluded (as before). The MERGE LEDGER is classified like the other
# tolerated ledgers (so the default audit/merge-ledger.jsonl is committed by the early audit commit -- its
# records from a previous run -- and a tampered one is refused with exit 2); only an SM_MERGE_LEDGER override
# pointing at a DIFFERENT, non-tolerated path inside the repo keeps the old exact-path exclusion (an override
# outside the repo needs none), and SM_STRICT_CLEAN=1 keeps the exclusion for any path.
# This script's own attempt records are appended after the merge as before and stay uncommitted dirt for
# the next run (nothing is committed after the push).
# This is the ONLY tool that asserts a clean PRIMARY checkout (verify-gate.sh/close-out.sh check the maker's
# worktree; doctor.sh/verify-tools-integrity.sh check plugin trees).
#
# Ledger reason_code is a CLOSED enum: SUCCESS | GATE_REFUSE | BRANCH_MISMATCH | MERGE_CONFLICT |
#             MERGE_REJECTED | PUSH_FAILED | PUSH_RACE_RECOVERED | PUSH_RACE_EXHAUSTED | LOCK_TIMEOUT, and in PR mode
#             HOLD_MISMATCH | PR_PUSH_FAILED | PR_CHECKS_FAILED | PR_TIMEOUT | PR_MERGE_REFUSED -- never freeform.
#             SUCCESS keeps its name; a PR-mode SUCCESS record also carries via="pr" and pr=<number>.
#
# Settled scope (do not re-litigate): no retry of anything OTHER than a confirmed push race (see
# P1 above -- bounded at 3 total attempts, never on a hook/protected-branch rejection), no
# rebase-in-place on refusal, no priority queue / fairness policy, no automatic stale-lock
# expiry/steal, single machine only.
#
# Accepted limitation (documented, not chased further): if $repo has (or at any point during this
# invocation acquires) an executable 'pre-push' hook (checked via _repo_has_pre_push_hook,
# respecting core.hooksPath, sampled before the first push attempt AND monotonically re-sampled --
# OR'd, never reset -- before every retry, so a hook seen at ANY sample point stays remembered even
# after it deletes/chmod's itself as its own last action), P1's push-race auto-recovery is disabled
# ENTIRELY for that repo -- every push failure is reported as PUSH_FAILED, never retried, even a
# genuine one. A LOCAL pre-push hook runs client-side, before git ever attempts the network-level
# push, so its stderr has no "remote: " relay prefix or any other structural marker distinguishing
# it from git's own client-generated race text -- unlike a server-side hook (pre-receive/update),
# which is always relayed through that exact, un-spoofable prefix. There is no text pattern that
# can safely tell "genuine race" from "pre-push hook's own arbitrary message" apart in that case,
# so this trades away auto-recovery specifically for repos with a local pre-push hook installed, in
# exchange for never retrying (and thereby hiding) a permanent policy rejection. A human can always
# retry the push manually in that case.
#
# A NARROWER residual of the same limitation, deliberately not chased further: monotonic
# re-sampling closes "a hook is installed sometime during the (potentially long) recovery
# fetch/merge, before the NEXT push" -- but the exact INSTANT between any one sample and the push
# it's immediately followed by is still, unavoidably, a real check-then-act gap (sampling closer to
# the push shrinks this window, it can never eliminate it structurally). Closing this fully would
# require detecting hook execution itself, not just presence -- a materially bigger change (e.g.
# GIT_TRACE instrumentation) for a scenario that requires an adversarial actor with filesystem
# write access to $repo/.git/hooks/, timed to a sub-second window, to exploit -- the same class of
# narrow, artificially-held-open timing risk already accepted elsewhere in this codebase (see
# bin/caffeinate-guard.sh's own documented PATH/supply-chain limitation).
#
# A SEPARATE, BROADER accepted limitation (also deliberately not chased): every classifier in this
# file (_is_ref_lock_race, _is_race, _is_hook_rejection, _repo_has_pre_push_hook) fundamentally
# trusts that the 'git' executable actually invoked is the genuine, unmodified system git. A
# PATH-precedence shim, a custom transport/SSH/credential helper, or any other substitute for the
# real 'git' binary can fabricate ANY output at all -- including a byte-for-byte copy of git's own
# "[rejected]"/"[remote rejected]"/"(incorrect old value provided)" structural summary lines this
# file relies on as unspoofable evidence, since those lines are only unspoofable when they are
# genuinely git-generated. This is the identical class of threat bin/caffeinate-guard.sh already
# documents and explicitly declines to defend against ("a PATH/supply-chain threat model outside
# this feature's scope") -- not a gap in the local-pre-push-hook detection (rounds 7-10 remain
# complete for that legitimate, ordinary git mechanism), but a categorically different, much
# broader trust boundary: an adversary who can substitute what 'git' itself prints can defeat every
# check in this script, not just its race classification, and no text-based check invoked via that
# same compromised 'git' could ever reliably detect its own compromise from inside this process.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERIFY_GATE="$SCRIPT_DIR/verify-gate.sh"
LEDGER_LOCK="$SCRIPT_DIR/ledger-lock.py"

# LOCK_DIR/LEDGER are resolved AFTER argument parsing (once --repo is known) and anchored to $repo by
# default -- see the comment above _acquire_lock's first call site for why: resolving these relative to
# the calling process's own ambient CWD (as an earlier revision did) would let two sub-agent-supervisors,
# each invoked from within their OWN worktree but targeting the SAME --repo, silently resolve to two
# different locks and never actually serialize against each other at all.
LOCK_HELD=0
PR_ERR_EARLY="${TMPDIR:-/tmp}/sm-mq-early.$$"
PR_TMP="" PR_WT="" PR_REASON="" PR_NUM="" PR_MERGED_SHA=""   # PR mode state (see _pr_cycle)

_release_lock() {
  _pr_cleanup   # PR mode: throwaway worktree + temp dir, on EVERY exit path (no-op in direct mode)
  if [ "$LOCK_HELD" = 1 ]; then
    rm -rf "$LOCK_DIR" 2>/dev/null || true
    LOCK_HELD=0
  fi
}
# A plain `trap ... INT TERM` only runs the handler and then RESUMES the script (it does not, by
# itself, terminate the process) -- so INT/TERM must release the lock and then re-raise the signal
# against ourselves with the trap disarmed, to get the normal kill-by-signal termination behavior
# (and its conventional 128+n exit code) instead of silently continuing past a caught signal.
_on_signal() {
  local sig="$1"
  _release_lock
  trap - EXIT INT TERM
  kill -s "$sig" "$$"
}
trap '_release_lock' EXIT
trap '_on_signal INT' INT
trap '_on_signal TERM' TERM

# Bounded wait-then-retry acquire. No automatic stale-lock steal by design -- a lock held past
# --wait-timeout fails closed (LOCK_TIMEOUT); a human notices and removes a truly stuck lock manually.
_acquire_lock() {
  local timeout="$1"
  mkdir -p "$(dirname "$LOCK_DIR")" 2>/dev/null || true
  local start=$SECONDS
  while true; do
    if mkdir "$LOCK_DIR" 2>/dev/null; then
      echo "$$" > "$LOCK_DIR/pid" 2>/dev/null || true
      LOCK_HELD=1
      return 0
    fi
    if [ $((SECONDS - start)) -ge "$timeout" ]; then
      return 1
    fi
    sleep 0.2
  done
}

# Prints the path of $2 relative to repo dir $1, for use as a git pathspec (git resolves bare
# pathspecs relative to the effective cwd, which is $1 since every git call here uses `-C "$1"`).
# Deliberately EXACT-PATH, not basename -- a basename-only exclusion (an earlier revision's bug) would
# swallow any unrelated path in the repo that merely shares that NAME, which is wrong. Prints NOTHING
# or something starting with "$1" -- callers should treat an empty result as "no exclusion needed/possible"
# and omit the pathspec entirely, never fall back to passing an absolute, out-of-repo path as a literal
# pathspec: git treats that as a real filesystem path and fatally errors 'outside repository' rather than
# just harmlessly not matching (verified empirically) -- so "no pathspec at all" is the correct no-op, not
# a special string.
_repo_relative_path() {
  local repo_abs target_abs
  repo_abs="$(cd "$1" 2>/dev/null && pwd)" || return
  if target_abs="$(cd "$(dirname "$2")" 2>/dev/null && pwd)"; then
    target_abs="$target_abs/$(basename "$2")"
  else
    # target's parent doesn't exist yet (e.g. the ledger's directory before any append has ever
    # happened) -- fall back to pure string-prefix matching against $1 as given, since LOCK_DIR/LEDGER
    # are constructed as "$repo/..." verbatim in the default (no-override) case; nothing can be "dirty"
    # under a directory that doesn't exist, so an empty result here is always safe either way.
    case "$2" in
      "$1"/*) target_abs="$repo_abs/${2#"$1"/}" ;;
      *) return ;;
    esac
  fi
  case "$target_abs" in
    "$repo_abs"/*) echo "${target_abs#"$repo_abs"/}" ;;
    "$repo_abs") echo "." ;;
    *) return ;;
  esac
}

# Prints the repo-relative path of the merge ledger to EXCLUDE from the clean-state check / audit commit, or
# nothing. Strict mode (SM_STRICT_CLEAN=1) and an in-repo override pointing at a NON-tolerated path keep the old
# exact-path exclusion; an out-of-repo override needs none; the default audit/merge-ledger.jsonl (or any override
# resolving to another tolerated ledger path) is NOT excluded, so bin/ledger-lock.py classifies it (pure-append,
# valid JSON, regular file) and the early audit commit carries it like the other tolerated ledgers.
_merge_ledger_exclusion() {
  # Team attempts never write this legacy aggregate (or its override), so no path is exempted.
  [ "${SM_TEAM_MODE:-}" != 1 ] || return 0
  local rel
  rel="$(_repo_relative_path "$repo" "$LEDGER")"
  [ -n "$rel" ] || return 0
  if [ "${SM_STRICT_CLEAN:-}" != "1" ]; then
    case "$rel" in
      audit/lens-coverage.jsonl|audit/merge-ledger.jsonl|audit/metrics.jsonl|decisions.jsonl|audit/INDEX.md) return 0;;
    esac
  fi
  echo "$rel"
}

# Append one JSONL record for this attempt. reason_code is a CLOSED enum -- never freeform --
# so the ledger stays usable for automated triage later. Returns nonzero if the write itself failed
# (e.g. mkdir -p / the append redirect hit a non-directory in the way) -- callers must check this and
# warn loudly rather than silently reporting overall success with a missing audit record.
_write_merge_record() {
  if [ "${SM_TEAM_MODE:-}" = 1 ]; then
    ( cd "$repo" && python3 "$SCRIPT_DIR/team-events.py" write --kind merge )
  else
    "$LEDGER_LOCK" append --path "$LEDGER"
  fi
}

_append_ledger() {
  local reason_code="$1" merged_sha="${2:-}" pr_num="${3:-}"
  if [ "${SM_TEAM_MODE:-}" != 1 ]; then mkdir -p "$(dirname "$LEDGER")" 2>/dev/null || true; fi
  python3 - "$branch" "$checked_sha" "${pre_merge_base_sha:-}" "$reason_code" "$merged_sha" "$pr_num" <<'EOF' | _write_merge_record
import json, sys, time
branch, checked_sha, pre_merge_base_sha, reason_code, merged_sha, pr_num = sys.argv[1:7]
rec = {
    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
    "branch": branch,
    "checked_sha": checked_sha,
    "pre_merge_base_sha": pre_merge_base_sha,
    "reason_code": reason_code,
}
if merged_sha:
    rec["merged_sha"] = merged_sha
if pr_num:
    rec["via"] = "pr"
    rec["pr"] = int(pr_num)
print(json.dumps(rec))
EOF
}

# All call sites warn on missing evidence. Legacy behavior is warning-only. Team SUCCESS returns 9
# if its event could not be written: the remote merge is real, but the attempt is not fully recorded.
_append_ledger_or_warn() {
  local reason_code="$1" merged_sha="${2:-}" pr_num="${3:-}" target="$LEDGER"
  [ "${SM_TEAM_MODE:-}" != 1 ] || target="${SM_TEAM_EVENTS_DIR:-${SM_AUDIT_DIR:-$repo/audit}/events}/merge"
  if ! _append_ledger "$reason_code" "$merged_sha" "$pr_num"; then
    echo "WARNING: failed to write the '$reason_code' record to merge history ($target) -- the durable audit-trail record was NOT written for this attempt. The observed git/merge/push outcome is unchanged, but its audit evidence is incomplete." >&2
    if [ "${SM_TEAM_MODE:-}" = 1 ] && [ "$reason_code" = SUCCESS ]; then return 9; fi
  fi
  return 0
}

# ============================== PR mode (--via-pr) ==============================
# Only reachable when via_pr=1 (see the header's "PR mode" section). Every gh call goes through _gh
# (argv only, no prompts, stdin closed, run from $repo); gh's JSON is classified by _pyj, never by eval.
_gh() {
  ( cd "$repo" && GH_PROMPT_DISABLED=1 GH_NO_UPDATE_NOTIFIER=1 GH_PAGER=cat python3 -c '
import subprocess, sys
try:
    result = subprocess.run(["gh", *sys.argv[1:]], stdin=subprocess.DEVNULL, timeout=30)
    sys.exit(result.returncode)
except subprocess.TimeoutExpired:
    print("UNKNOWN: gh request timed out; remote state is not absence", file=sys.stderr)
    sys.exit(9)
' "$@" )
}

IFS= read -r -d '' PR_PY <<'PYEOF' || true
import json, re, sys
mode = sys.argv[1]
SHA = re.compile(r"[0-9a-f]{40}")
def clean(x):
    return re.sub(r"[^\x20-\x7e]", "?", str(x))[:100]
try:
    d = json.load(sys.stdin)
except ValueError:
    print("ERR"); sys.exit(0)
try:
    if mode == "open":
        assert isinstance(d, list)
        if not d:
            print("NONE")
        elif len(d) > 1:
            print("MULTI")
        else:
            n, o = d[0]["number"], d[0]["headRefOid"]
            assert isinstance(n, int) and SHA.fullmatch(o)
            print("ONE", n, o)
    elif mode == "merged":
        assert isinstance(d, list)
        rows = []
        for e in d:
            n, m, h = e["number"], (e.get("mergeCommit") or {}).get("oid", ""), e["headRefOid"]
            assert type(n) is int and n > 0 and SHA.fullmatch(m or "") and SHA.fullmatch(h or "")
            rows.append(f"{n} {m} {h}")
        print("\n".join(rows))
    elif mode == "checks":
        assert isinstance(d, list)
        if not d:
            print("EMPTY")
        else:
            bad = [clean(c.get("name", "?")) for c in d if c.get("bucket") in ("fail", "cancel")]
            if bad:
                print("FAIL " + ",".join(bad))
            elif all(c.get("bucket") in ("pass", "skipping") for c in d):
                print("PASS")
            else:
                print("PENDING")
    elif mode == "view":
        assert isinstance(d, dict)
        o = (d.get("mergeCommit") or {}).get("oid", "")
        print(clean(d["state"]), clean(d["mergeStateStatus"]), clean(d["headRefOid"]), o if SHA.fullmatch(o or "") else "-")
    elif mode == "repo":
        print({True: "true", False: "false"}.get(d.get(sys.argv[2]), "unknown"))
except (AssertionError, KeyError, TypeError, AttributeError):
    print("ERR")
PYEOF
_pyj() { python3 -c "$PR_PY" "$@"; }

_pr_err_line() { sed -n '1,3p' "$PR_TMP/err" 2>/dev/null | cut -c1-300 | tr -c '[:print:]\n' '?'; }

_pr_drop_wt() {
  [ -n "$PR_WT" ] || return 0
  git -C "$repo" worktree remove --force "$PR_WT" >/dev/null 2>&1 || true
  rm -rf "$PR_WT" 2>/dev/null || true
  git -C "$repo" worktree prune >/dev/null 2>&1 || true
  PR_WT=""
}
_pr_cleanup() {
  _pr_drop_wt
  [ -z "$PR_TMP" ] || { rm -rf "$PR_TMP" 2>/dev/null || true; PR_TMP=""; }
}

# True only if URL's HOST is exactly github.com (case-insensitive) in one of the three forms gh/git use:
# https://[userinfo@]host[:port]/path, ssh://[user@]host[:port]/path, scp-like [user@]host:path. Anything else
# (file paths, other hosts, hosts merely containing/ending in github.com, https://github.com@evil/x) is refused.
_pr_origin_ok() {
  local url="$1" auth hp host port path
  case "$url" in ''|*[!A-Za-z0-9._~:/@%+-]*) return 1;; esac
  case "$url" in
    https://*|ssh://*)
      auth="${url#*://}"; path="${auth#*/}"; auth="${auth%%/*}"
      [ "$path" != "${url#*://}" ] && [ -n "$path" ] || return 1
      hp="${auth##*@}"; host="${hp%%:*}"
      if [ "$hp" != "$host" ]; then port="${hp#*:}"; case "$port" in ''|*[!0-9]*) return 1;; esac; fi;;
    *://*|/*|.*) return 1;;
    *:*)
      auth="${url%%:*}"; path="${url#*:}"
      case "$auth" in */*) return 1;; esac
      [ -n "$path" ] || return 1
      host="${auth##*@}";;
    *) return 1;;
  esac
  [ "$(printf '%s' "$host" | tr 'A-Z' 'a-z')" = github.com ]
}

_pr_precheck() {   # before the lock / any side effect: exit 2 on anything unusable
  case "$hold_id" in
    '') echo "--via-pr needs --hold-id ID (the answered hold bound to --checked-sha)" >&2; exit 2;;
    *[!a-zA-Z0-9_-]*) echo "invalid --hold-id (allowed charset: [a-zA-Z0-9_-])" >&2; exit 2;;
  esac
  [ "${#hold_id}" -le 64 ] || { echo "invalid --hold-id (max 64 chars)" >&2; exit 2; }
  case "$pr_timeout$pr_poll" in ''|*[!0-9]*) echo "invalid --pr-timeout / SM_PR_POLL_INTERVAL (want non-negative integers)" >&2; exit 2;; esac
  case "$pr_method" in merge|squash|rebase) ;; *) echo "invalid SM_PR_MERGE_METHOD: $pr_method (merge|squash|rebase)" >&2; exit 2;; esac
  [ "${#pr_summary}" -le 500 ] || { echo "--summary is ${#pr_summary} chars (max 500)" >&2; exit 2; }
  command -v gh >/dev/null 2>&1 || { echo "ERROR: --via-pr needs the GitHub CLI 'gh' on PATH (not found) -- nothing was touched." >&2; exit 2; }
  _gh auth status >/dev/null 2>&1 || { echo "ERROR: 'gh auth status' failed -- gh is not authenticated (run 'gh auth login' yourself; this script never prompts) -- nothing was touched." >&2; exit 2; }
  _pr_origin_ok "$(git -C "$repo" config --get remote.origin.url 2>/dev/null)" \
    || { echo "ERROR: --via-pr needs an 'origin' remote on github.com (https://[user@]github.com[:port]/o/r, ssh://[user@]github.com[:port]/o/r or [user@]github.com:o/r) -- nothing was touched." >&2; exit 2; }
  if [ "$merge_queue" = 1 ]; then
    [ "$pr_method" = merge ] || { echo "ERROR: SM_MERGE_QUEUE=1 needs SM_PR_MERGE_METHOD=merge (got $pr_method) -- nothing was touched." >&2; exit 2; }
    # discover the configured queue BEFORE any side effect: absent / non-MERGE / unreadable all fail closed
    python3 "$SCRIPT_DIR/merge-queue.py" discover --repo "$repo" --base "$base" >/dev/null 2>"$PR_ERR_EARLY" \
      || { echo "ERROR: SM_MERGE_QUEUE=1 but the GitHub merge queue for '$base' is unusable -- nothing was touched:" >&2; sed -n '1,3p' "$PR_ERR_EARLY" | cut -c1-300 >&2; rm -f "$PR_ERR_EARLY"; exit 2; }
    rm -f "$PR_ERR_EARLY"
  fi
}

_pr_check_hold() {   # read-only: answered hold bound to the exact checked sha (or a delta-equivalent tip, see hold.py)
  local rc=0 hargs
  hargs=(check-merge --id "$hold_id" --sha "$checked_sha" --task "${branch#sm/}" --repo "$repo" --base "$base" --branch "$branch")
  # Events belong to the target repo even with an explicit legacy-ledger override. Preserve an
  # explicit relative override's caller-CWD meaning before switching into the target repo.
  local hold_ledger="${SM_HOLD_LEDGER:-}"
  if [ -n "$hold_ledger" ]; then
    case "$hold_ledger" in /*) ;; *) hold_ledger="$PWD/$hold_ledger";; esac
    ( cd "$repo" && SM_HOLD_LEDGER="$hold_ledger" python3 "$SCRIPT_DIR/hold.py" "${hargs[@]}" ) 2>"$PR_TMP/err" >/dev/null || rc=$?
  else
    ( cd "$repo" && python3 "$SCRIPT_DIR/hold.py" "${hargs[@]}" ) 2>"$PR_TMP/err" >/dev/null || rc=$?
  fi
  if [ "$rc" -eq 0 ] && [ -s "$PR_TMP/err" ]; then sed -n '1p' "$PR_TMP/err" | cut -c1-400 | sed 's/^/NOTE: /' >&2; fi
  return "$rc"
}

# After GitHub merged: sync the primary WITHOUT touching its dirty ledger files (never reset/checkout/stash).
_pr_finish() {   # _pr_finish REMOTE_BRANCH [MERGE_COMMIT_OID [EXPECTED_HEAD]] -- only after an OBSERVED merge
  local rb="$1" moid="${2:-}" ehead="${3:-}" ff_out fetched=0 remote_head proof_rc
  local -a delete_cmd=(git -C "$repo" push origin --delete "$rb")
  if [ "$merge_queue" = 1 ]; then
    [[ "$ehead" =~ ^[0-9a-f]{40}$ ]] || { echo "UNKNOWN: no exact expected PR head; preserving the remote branch." >&2; PR_REASON=PR_PUSH_FAILED; return 9; }
    # Conditional deletion ONLY, never a forced branch update. The lease prevents deleting a
    # colleague's new commits if the ref moves between ls-remote and the push advertisement.
    delete_cmd+=("--force-with-lease=refs/heads/$rb:$ehead")
  fi
  if ! printf '%s' "$moid" | grep -Eq '^[0-9a-f]{40}$'; then
    echo "UNKNOWN: no valid remote mergeCommit oid; not reporting SUCCESS or cleaning up." >&2
    PR_REASON=PR_PUSH_FAILED; return 9
  fi
  if git -C "$repo" fetch origin "+refs/heads/$base:refs/remotes/origin/$base" >/dev/null 2>&1; then fetched=1
  elif [ "$merge_queue" = 1 ]; then
    echo "UNKNOWN: PR merged remotely, but fetching $base failed; local resources retained for resumption." >&2
    PR_REASON=PR_PUSH_FAILED; return 9
  else echo "WARNING: git fetch origin $base failed after the merge -- local '$base' was not synced." >&2; fi
  PR_MERGED_SHA="$moid"  # Only the observed mergeCommit, never a stale/moved base tip.
  if [ "$fetched" = 1 ]; then
    if ! git -C "$repo" cat-file -e "$moid^{commit}" 2>/dev/null; then
      echo "UNKNOWN: observed merge commit is unavailable after fetching $base; resources retained." >&2
      PR_REASON=PR_PUSH_FAILED; return 9
    fi
    proof_rc=0
    git -C "$repo" merge-base --is-ancestor "$moid" "refs/remotes/origin/$base" 2>/dev/null || proof_rc=$?
    if [ "$proof_rc" != 0 ]; then
      echo "REFUSE/UNKNOWN: observed merge commit is not proven integrated into origin/$base; resources retained." >&2
      PR_REASON=PR_MERGE_REFUSED; [ "$proof_rc" = 1 ] && return 12; return 9
    fi
    if [ -n "$ehead" ]; then
      proof_rc=0
      git -C "$repo" merge-base --is-ancestor "$ehead" "$moid" 2>/dev/null || proof_rc=$?
      if [ "$proof_rc" != 0 ]; then
        echo "REFUSE/UNKNOWN: merge commit does not prove the reviewed PR head's ancestry; resources retained." >&2
        PR_REASON=PR_MERGE_REFUSED; [ "$proof_rc" = 1 ] && return 12; return 9
      fi
    fi
  fi
  if ! remote_head="$(git -C "$repo" ls-remote --heads origin "refs/heads/$rb" 2>/dev/null)"; then
    echo "UNKNOWN: cannot inspect remote branch $rb; no cleanup performed." >&2
    PR_REASON=PR_PUSH_FAILED; return 9
  fi
  if [ -n "$remote_head" ]; then
    if [ "$remote_head" != "${remote_head%%$'\t'*}"$'\t'"refs/heads/$rb" ] || ! [[ "${remote_head%%$'\t'*}" =~ ^[0-9a-f]{40}$ ]]; then
      echo "UNKNOWN: malformed remote branch query; preserving resources." >&2; PR_REASON=PR_PUSH_FAILED; return 9
    fi
    if [ -n "$ehead" ] && [ "${remote_head%%$'\t'*}" != "$ehead" ]; then
      echo "REFUSE: remote branch $rb moved from the observed PR head; not deleting it." >&2
      PR_REASON=PR_MERGE_REFUSED; return 12
    fi
    "${delete_cmd[@]}" >/dev/null 2>&1 || {
      echo "UNKNOWN: PR merged but remote branch cleanup failed; local resources retained." >&2
      PR_REASON=PR_PUSH_FAILED; return 9
    }
  fi
  [ "$fetched" = 1 ] || return 0
  if ! ff_out="$(git -C "$repo" merge --ff-only "refs/remotes/origin/$base" 2>&1)"; then
    echo "NOTE: the PR merged on GitHub, but local '$base' in $repo could not be fast-forwarded (a dirty ledger file the merge touches, or local '$base' diverged). Nothing was discarded. When ready: git -C $repo merge --ff-only origin/$base" >&2
    printf '%s\n' "$ff_out" | sed -n '1,3p' | cut -c1-300 >&2
    if [ "$merge_queue" = 1 ]; then PR_REASON=PR_PUSH_FAILED; return 9; fi
  fi
}

# ONE cycle, used for the task PR and (optionally) the audit-only PR:
#   _pr_cycle NAME TITLE MERGE_SHA   (MERGE_SHA empty = audit-only: head is local base itself)
# returns 0 merged (PR_NUM, PR_MERGED_SHA set) | 2 foreign local commits | 3 merge conflict/rejected | 9 gh/push |
# 10 check failed | 11 timeout | 12 refused; PR_REASON = ledger reason_code to log ("" = unlogged precondition).
# Team exemptions are object-backed NEW regular files only; legacy keeps its path-only policy.
_bookkeeping_delta() {
  if [ "${SM_TEAM_MODE:-}" = 1 ]; then
    "$LEDGER_LOCK" verify-new-delta --repo "$repo" --base "$1" --head "$2"
  else
    git -C "$repo" diff --no-renames --name-only "$1" "$2" -- | "$LEDGER_LOCK" tolerated
  fi
}

_pr_cycle() {
  local name="$1" title="$2" msha="$3" rb="sm-pr/$1" kind=task
  local c subj bad="" bad_n=0 audit_n=0 res head="" P="" n oid tree lsout url merged_n="" merged_oid=""
  local merge_output merge_rc unmerged mflag mkey allowed start errs=0 empties=0 views=0 req=1 out state mss vhead moid basis qok mq_rc mq_out
  [ -n "$msha" ] || kind=audit
  PR_REASON="" PR_NUM=""

  # 1. only ledger-only audit commits may be local-only on base (anything else would ride into the PR unreviewed)
  if ! git -C "$repo" fetch origin "+refs/heads/$base:refs/remotes/origin/$base" >/dev/null 2>"$PR_TMP/err"; then
    echo "ERROR: could not fetch origin/$base (network/remote?):" >&2; _pr_err_line >&2
    PR_REASON=PR_PUSH_FAILED; return 9
  fi
  local local_commits
  if ! local_commits="$(git -C "$repo" rev-list "refs/remotes/origin/$base..refs/heads/$base")"; then
    echo "UNKNOWN: cannot enumerate local commits; refusing PR creation." >&2; PR_REASON=PR_PUSH_FAILED; return 9
  fi
  for c in $local_commits; do
    subj="$(git -C "$repo" log -1 --format=%s "$c")"
    case "$subj" in
      "audit: ledgers"*) ;;
      *) bad="$bad ${c:0:12}"; bad_n=$((bad_n+1)); continue;;
    esac
    if [ "$(git -C "$repo" rev-list --parents -n1 "$c" | wc -w | tr -d ' ')" != 2 ] \
       || ! _bookkeeping_delta "$c^" "$c"; then
      bad="$bad ${c:0:12}"; bad_n=$((bad_n+1)); continue
    fi
    audit_n=$((audit_n+1))
  done
  if [ "$bad_n" -gt 0 ]; then
    echo "ERROR: local '$base' in $repo has $bad_n unpushed commit(s) that are not ledger-only audit commits (${bad# }) -- in PR mode they would ride into the PR unreviewed. Push them, or move them to a task branch, first. Nothing was pushed or opened." >&2
    return 2
  fi

  # Behind origin/<base> with no unpushed ledger commits: fast-forward the primary (never reset). Ahead with ledger-only
  # commits: they are carried into the PR in step 3 instead. A refused fast-forward only prints a NOTE.
  origin_only_n="$(git -C "$repo" rev-list --count "refs/heads/$base..refs/remotes/origin/$base" 2>/dev/null || echo 0)"
  if [ "$audit_n" -eq 0 ] && [ "${origin_only_n:-0}" -gt 0 ]; then
    git -C "$repo" merge --ff-only "refs/remotes/origin/$base" >/dev/null 2>"$PR_TMP/err" \
      || echo "NOTE: local '$base' in $repo could not be fast-forwarded to origin/$base (a dirty file in the way?); the PR is built on origin/$base instead. Nothing was discarded." >&2
  fi

  # 2. idempotency: adopt an existing open PR (only if it is exactly this task's work), or refuse
  res="$(_gh pr list --head "$rb" --state open --json number,headRefOid 2>"$PR_TMP/err" | _pyj open)"
  case "$res" in
    NONE) ;;
    "ONE "*)
      read -r _ PR_NUM head <<<"$res"
      if [ "$kind" = audit ]; then
        echo "REFUSE: an open PR (#$PR_NUM) already exists for $rb -- close or merge it, then re-run." >&2; PR_REASON=PR_MERGE_REFUSED; return 12
      fi
      if ! git -C "$repo" fetch origin "refs/heads/$rb" >/dev/null 2>"$PR_TMP/err"; then
        echo "ERROR: could not fetch $rb from origin:" >&2; _pr_err_line >&2; PR_REASON=PR_PUSH_FAILED; return 9
      fi
      basis="refs/remotes/origin/$base" qok=1
      if [ "$merge_queue" = 1 ]; then
        # queued PRs may be BEHIND: compare against the base P was built on (P^1), which must be origin/<base> + ledger-only commits
        if [ "$(git -C "$repo" rev-list --parents -n1 "$head" | wc -w | tr -d ' ')" = 3 ] \
           && [ "$(git -C "$repo" rev-parse "$head^2" 2>/dev/null)" = "$msha" ] \
           && basis="$(git -C "$repo" merge-base "refs/remotes/origin/$base" "$head^1" 2>/dev/null)" \
           && _bookkeeping_delta "$basis" "$head^1"; then
          basis="$head^1"
        else qok=0; fi
      fi
      tree="$(git -C "$repo" merge-tree --write-tree "$basis" "$msha" 2>/dev/null)" || tree=""
      tree="${tree%%$'\n'*}"
      if [ "$qok" != 1 ] || [ "$(git -C "$repo" rev-parse FETCH_HEAD 2>/dev/null)" != "$head" ] \
         || ! git -C "$repo" merge-base --is-ancestor "$msha" "$head" 2>/dev/null \
         || [ -z "$tree" ] \
         || ! _bookkeeping_delta "$tree" "$head"; then
        echo "REFUSE: open PR #$PR_NUM (head ${head:0:12}) for $rb is not exactly this task's reviewed work (checked sha not an ancestor, or it differs from origin/$base + the checked sha in non-ledger files). Close the stale PR and re-run." >&2
        PR_REASON=PR_MERGE_REFUSED; return 12
      fi
      P="$head"; echo "NOTE: adopting the open PR #$PR_NUM for $rb (head ${P:0:12}); not pushing or creating anything." >&2;;
    MULTI) echo "REFUSE: several open PRs for head $rb -- close the stale ones and re-run." >&2; PR_REASON=PR_MERGE_REFUSED; return 12;;
    *) echo "ERROR: 'gh pr list' failed or returned unusable output:" >&2; _pr_err_line >&2; PR_REASON=PR_PUSH_FAILED; return 9;;
  esac

  if [ -z "$P" ]; then
    # 2b. already merged earlier (crash after the merge)? treat as success
    if [ "$kind" = task ]; then
      local merged_history
      if ! merged_history="$(_gh pr list --head "$rb" --base "$base" --state merged --json number,headRefOid,mergeCommit 2>"$PR_TMP/err" | _pyj merged)" || [ "$merged_history" = ERR ]; then
        echo "UNKNOWN: merged PR history cannot be read; refusing to treat it as empty." >&2; PR_REASON=PR_PUSH_FAILED; return 9
      fi
      while read -r n oid head; do
        [ -n "$oid" ] || continue
        if git -C "$repo" merge-base --is-ancestor "$msha" "$head" 2>/dev/null; then
          if [ "$merge_queue" = 1 ]; then
            # A merged PR is not approval of every descendant of msha. Apply the same
            # pinned two-parent/clean-tree/base-bookkeeping proof as open-PR adoption.
            # Use the observed merge's PRE-integration base: current origin/base already
            # contains this PR and would hide extra work in the PR head's first parent.
            if [ "$(git -C "$repo" rev-list --parents -n1 "$head" | wc -w | tr -d ' ')" != 3 ] \
               || [ "$(git -C "$repo" rev-parse "$head^2" 2>/dev/null)" != "$msha" ] \
               || ! basis="$(git -C "$repo" merge-base "$oid^1" "$head^1" 2>/dev/null)" \
               || ! _bookkeeping_delta "$basis" "$head^1" \
               || ! tree="$(git -C "$repo" merge-tree --write-tree "$head^1" "$msha" 2>/dev/null)" \
               || ! _bookkeeping_delta "${tree%%$'\n'*}" "$head"; then
              echo "REFUSE: merged PR #$n is not exactly this task's reviewed work; retaining resources." >&2
              PR_REASON=PR_MERGE_REFUSED; return 12
            fi
          fi
          merged_n="$n"; merged_oid="$oid"; P="$head"; break
        fi
      done <<< "$merged_history"
      if [ -n "$merged_n" ]; then
        PR_NUM="$merged_n"; echo "NOTE: PR #$PR_NUM for $rb is already MERGED and contains the checked sha -- not merging again." >&2
        _pr_finish "$rb" "$merged_oid" "$P" || return "$?"
        return 0
      fi
    fi
    # 2c. a remote branch without an open PR is never overwritten
    if ! lsout="$(git -C "$repo" ls-remote --heads origin "refs/heads/$rb" 2>"$PR_TMP/err")"; then
      echo "ERROR: could not query origin:" >&2; _pr_err_line >&2; PR_REASON=PR_PUSH_FAILED; return 9
    fi
    if [ -n "$lsout" ]; then
      echo "REFUSE: remote branch $rb already exists on origin without an open PR -- never overwritten. Inspect it, then delete it (git push origin --delete $rb) and re-run." >&2
      PR_REASON=PR_MERGE_REFUSED; return 12
    fi

    # 3. build P in a THROWAWAY detached worktree based on origin/<base> (never the primary checkout, never a rewrite of
    #    local history): local ledger-only commits, if any, are carried in by a merge (a plain fast-forward when local is
    #    merely ahead); the task merge then goes on top. Ledger commits that cannot be carried cleanly are refused
    #    (MERGE_CONFLICT, nothing pushed). Pure-append ledgers may be carried with -X union (both sides appended lines).
    PR_WT="$PR_TMP/wt"
    if ! git -C "$repo" worktree add -q --detach "$PR_WT" "refs/remotes/origin/$base" >/dev/null 2>"$PR_TMP/err"; then
      PR_WT=""; echo "ERROR: could not create the throwaway worktree:" >&2; _pr_err_line >&2; return 2
    fi
    if [ "$audit_n" -gt 0 ]; then
      carry_msg="audit: carry local ledger commits of $base onto origin/$base"
      carry_out="$(git -C "$PR_WT" merge --ff --no-edit -m "$carry_msg" "refs/heads/$base" 2>&1)"; carry_rc=$?
      if [ "$carry_rc" -ne 0 ]; then
        conflicts="$(git -C "$PR_WT" diff --name-only --diff-filter=U 2>/dev/null)"
        # Only pure-append ledgers may be resolved here: both sides appended lines to the same base, so origin's lines
        # followed by the local appended lines is exact (nothing is dropped). Any other conflicting path is refused.
        if [ "${SM_TEAM_MODE:-}" != 1 ] && [ -n "$conflicts" ] && ! printf '%s\n' "$conflicts" | grep -vxF -e audit/metrics.jsonl -e audit/merge-ledger.jsonl -e audit/lens-coverage.jsonl -e decisions.jsonl >/dev/null; then
          python3 - "$PR_WT" $conflicts >"$PR_TMP/carry_err" 2>&1 <<'LEDGER_CARRY_PY' && git -C "$PR_WT" commit -q --no-edit -m "$carry_msg" && carry_rc=0
import subprocess, sys
wt, files = sys.argv[1], sys.argv[2:]
def git(*args, **kw):
    return subprocess.run(["git", "-C", wt, *args], **kw)
for f in files:
    stage = {n: git("show", ":%d:%s" % (n, f), capture_output=True).stdout for n in (1, 2, 3)}
    base, ours, theirs = stage[1], stage[2], stage[3]
    if not (ours.startswith(base) and theirs.startswith(base)):
        sys.exit("%s: not a pure append on both sides" % f)
    with open(wt + "/" + f, "wb") as out:
        out.write(ours + theirs[len(base):])
    if git("add", "--", f).returncode != 0:
        sys.exit("%s: git add failed" % f)
LEDGER_CARRY_PY
          carry_out="$(cat "$PR_TMP/carry_err" 2>/dev/null)"
        fi
        [ "$carry_rc" -eq 0 ] || git -C "$PR_WT" merge --abort >/dev/null 2>&1 || true
      fi
      if [ "$carry_rc" -ne 0 ]; then
        _pr_drop_wt
        echo "DIVERGED: local '$base' in $repo has $audit_n ledger-only commit(s) that cannot be carried onto origin/$base cleanly (conflicting: $(printf '%s' "$conflicts" | tr '\n' ' ')). Nothing was pushed or opened. Reconcile the ledger files by hand, then re-run." >&2
        printf '%s\n' "$carry_out" | sed -n '1,4p' | cut -c1-300 >&2
        PR_REASON=MERGE_CONFLICT; return 3
      fi
    fi
    if [ "$kind" = task ]; then
      merge_output="$(git -C "$PR_WT" merge --no-ff "$msha" -m "$message" 2>&1)"; merge_rc=$?
      if [ "$merge_rc" -ne 0 ]; then
        unmerged="$(git -C "$PR_WT" ls-files -u 2>/dev/null)"
        git -C "$PR_WT" merge --abort >/dev/null 2>&1 || true
        _pr_drop_wt
        if [ -n "$unmerged" ]; then
          echo "MERGE CONFLICT merging '$branch' into '$base' (aborted in the throwaway worktree, $repo left unchanged):" >&2; PR_REASON=MERGE_CONFLICT
        else
          echo "MERGE REJECTED merging '$branch' into '$base' -- git refused before any real content conflict occurred (likely a pre-merge-commit hook). Aborted, $repo left unchanged. git's own output:" >&2; PR_REASON=MERGE_REJECTED
        fi
        printf '%s\n' "$merge_output" >&2
        return 3
      fi
    fi
    P="$(git -C "$PR_WT" rev-parse HEAD)"
    _pr_drop_wt

    # 4. plain (never force) push of P to a NEW branch, then open the PR
    if ! LC_ALL=C git -C "$repo" push origin "$P:refs/heads/$rb" >"$PR_TMP/out" 2>&1; then
      echo "PUSH FAILED pushing $rb to origin (nothing was pushed to '$base'):" >&2; sed -n '1,8p' "$PR_TMP/out" | cut -c1-300 >&2
      PR_REASON=PR_PUSH_FAILED; return 9
    fi
    if ! python3 - "$PR_TMP/body.md" "$kind" "$name" "$hold_id" "$checked_sha" "$branch" "$audit_n" "$pr_summary" <<'PYEOF'
import re, sys
out, kind, task, hold, sha, branch, audit_n, summary = sys.argv[1:9]
summary = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", summary)[:500]
if kind == "audit":
    lines = [f"Audit-only PR: ledger commits after the merge of `{task[len('audit-'):]}`; no code change.", "",
             f"- Hold id: {hold}", f"- Audit commits: {audit_n}"]
else:
    lines = [f"- Task: {task}", f"- Hold id: {hold}", f"- Checked sha: {sha}", f"- Branch: {branch}",
             f"- Audit commits included: {audit_n}"]
    if summary.strip():
        lines += ["", "Summary:", summary]
lines += ["", "---", "Opened by bin/merge-sequencer.sh (PR mode). The merge is a merge commit pinned to the exact head sha above."]
open(out, "w").write("\n".join(lines) + "\n")
PYEOF
    then
      if [ "$merge_queue" != 1 ]; then git -C "$repo" push origin --delete "$rb" >/dev/null 2>&1 || true; fi
      echo "ERROR: could not write the PR body file (queue mode retains the remote branch for inspection)." >&2; PR_REASON=PR_PUSH_FAILED; return 9
    fi
    if ! url="$(_gh pr create --base "$base" --head "$rb" --title "$title" --body-file "$PR_TMP/body.md" 2>"$PR_TMP/err")"; then
      # A failed/timed-out create is UNKNOWN: a PR may exist, or a colleague may have
      # advanced the branch. Queue mode never destroys that remote state on failure.
      if [ "$merge_queue" != 1 ]; then git -C "$repo" push origin --delete "$rb" >/dev/null 2>&1 || true; fi
      echo "ERROR: 'gh pr create' failed (queue mode retains the remote branch):" >&2; _pr_err_line >&2; PR_REASON=PR_PUSH_FAILED; return 9
    fi
    url="$(printf '%s\n' "$url" | tail -n 1)"; PR_NUM="${url##*/}"
    case "$PR_NUM" in
      ''|*[!0-9]*) echo "ERROR: could not read the PR number from gh's output; remote branch $rb was left in place." >&2; PR_REASON=PR_PUSH_FAILED; return 9;;
    esac
    echo "NOTE: opened PR #$PR_NUM ($rb -> $base), ${P:0:12}" >&2
  fi

  # 4q. GitHub merge queue (SM_MERGE_QUEUE=1): GitHub owns combined-candidate checks and ordering, so none of the legacy
  #     required-check wait / BEHIND gate below applies. Success only after the PR is OBSERVED merged (exact head/base).
  if [ "$merge_queue" = 1 ]; then
    mq_rc=0
    mq_out="$(python3 "$SCRIPT_DIR/merge-queue.py" merge --repo "$repo" --base "$base" --pr "$PR_NUM" --head "$P" \
              --timeout "$pr_timeout" --interval "$pr_poll" 2>"$PR_TMP/err")" || mq_rc=$?
    sed -n '1,6p' "$PR_TMP/err" | cut -c1-400 >&2
    case "$mq_rc" in
      0) read -r state moid <<<"$mq_out"
         if [ "$state" != MERGED ] || ! printf '%s' "$moid" | grep -Eq '^[0-9a-f]{40}$'; then
           echo "ERROR: merge-queue helper gave no verified MERGED result; PR #$PR_NUM not reported merged." >&2; PR_REASON=PR_PUSH_FAILED; return 9
         fi
         _pr_finish "$rb" "$moid" "$P" || return "$?"
         return 0;;
      9) PR_REASON=PR_PUSH_FAILED; return 9;;
      10) PR_REASON=PR_CHECKS_FAILED; return 10;;
      11) PR_REASON=PR_TIMEOUT; return 11;;
      *) PR_REASON=PR_MERGE_REFUSED; return 12;;
    esac
  fi

  # 5. read-only notes: branch protection, allowed merge methods (never changes any GitHub setting)
  if _gh api "repos/{owner}/{repo}/branches/$base/protection" >/dev/null 2>"$PR_TMP/err"; then
    echo "NOTE: $base is branch-protected on GitHub; required reviews/checks are NOT bypassed." >&2
  elif grep -q '404\|Not Found' "$PR_TMP/err"; then
    echo "NOTE: $base is not branch-protected on GitHub." >&2
  else
    echo "NOTE: could not read $base's branch protection (continuing; GitHub enforces it at merge time): $(_pr_err_line | sed -n 1p)" >&2
  fi
  case "$pr_method" in
    squash) mflag=--squash; mkey=allow_squash_merge; echo "WARNING: SM_PR_MERGE_METHOD=squash breaks the exact-SHA lineage (the branch tip will not be an ancestor of '$base')." >&2;;
    rebase) mflag=--rebase; mkey=allow_rebase_merge; echo "WARNING: SM_PR_MERGE_METHOD=rebase breaks the exact-SHA lineage (the branch tip will not be an ancestor of '$base')." >&2;;
    *) mflag=--merge; mkey=allow_merge_commit;;
  esac
  allowed="$(_gh api "repos/{owner}/{repo}" 2>/dev/null | _pyj repo "$mkey")"
  if [ "$allowed" = false ]; then
    echo "REFUSE: this GitHub repo does not allow the '$pr_method' merge method ($mkey=false); PR #$PR_NUM was left open. Allow merge commits in the repo settings (only a merge commit keeps the reviewed sha an ancestor of '$base')." >&2
    PR_REASON=PR_MERGE_REFUSED; return 12
  fi

  # 6. bounded wait for checks (names only in logs)
  start=$SECONDS
  while :; do
    if [ "$req" = 1 ]; then
      out="$(_gh pr checks "$PR_NUM" --required --json name,state,bucket 2>"$PR_TMP/err")"
    else
      out="$(_gh pr checks "$PR_NUM" --json name,state,bucket 2>"$PR_TMP/err")"
    fi
    res="$(printf '%s' "$out" | _pyj checks)"
    if [ "$res" = ERR ]; then
      if [ "$req" = 1 ] && grep -qi 'unknown flag' "$PR_TMP/err"; then req=0; continue; fi
      if grep -qi 'no checks reported\|no required checks' "$PR_TMP/err"; then
        res=EMPTY
      else
        errs=$((errs+1))
        if [ "$errs" -ge 3 ]; then
          echo "ERROR: 'gh pr checks' failed $errs times in a row (PR #$PR_NUM left open):" >&2; _pr_err_line >&2
          PR_REASON=PR_PUSH_FAILED; return 9
        fi
      fi
    else
      errs=0
    fi
    [ "$res" = EMPTY ] || empties=0
    case "$res" in
      PASS) break;;
      EMPTY)
        empties=$((empties+1))
        # ponytail: 3 consecutive empty polls = "no CI configured" (GitHub can register checks a moment after PR creation)
        if [ "$empties" -ge 3 ]; then echo "NOTE: PR #$PR_NUM has no (required) checks configured -- proceeding." >&2; break; fi;;
      FAIL*)
        echo "REFUSE: required check(s) failed on PR #$PR_NUM -- merging NOTHING: ${res#FAIL }" >&2
        PR_REASON=PR_CHECKS_FAILED; return 10;;
    esac
    if [ $((SECONDS - start)) -ge "$pr_timeout" ]; then
      echo "TIMEOUT: PR #$PR_NUM checks still pending after ${pr_timeout}s -- not merged. The PR stays open; the next run adopts it." >&2
      PR_REASON=PR_TIMEOUT; return 11
    fi
    sleep "$pr_poll"
  done

  # 7. merge exactly P as a merge commit (TOCTOU: --match-head-commit); reviews/protection are never bypassed
  while :; do
    res="$(_gh pr view "$PR_NUM" --json state,mergeStateStatus,headRefOid,mergeCommit 2>"$PR_TMP/err" | _pyj view)"
    read -r state mss vhead moid <<<"$res"
    case "$state" in
      OPEN) ;;
      MERGED) [ "$vhead" = "$P" ] || { PR_REASON=PR_MERGE_REFUSED; return 12; }
              echo "NOTE: PR #$PR_NUM was already merged out of band." >&2
              _pr_finish "$rb" "${moid#-}" "$P" || return "$?"
              return 0;;
      ERR) views=$((views+1))
           if [ "$views" -lt 3 ]; then sleep "$pr_poll"; continue; fi
           echo "ERROR: 'gh pr view' failed repeatedly (PR #$PR_NUM left open):" >&2; _pr_err_line >&2; PR_REASON=PR_PUSH_FAILED; return 9;;
      *) echo "REFUSE: PR #$PR_NUM is $state, not OPEN." >&2; PR_REASON=PR_MERGE_REFUSED; return 12;;
    esac
    if [ "$vhead" != "$P" ]; then
      echo "REFUSE: PR #$PR_NUM head moved (now ${vhead:0:12}, expected ${P:0:12}) -- not merging." >&2; PR_REASON=PR_MERGE_REFUSED; return 12
    fi
    case "$mss" in
      CLEAN|HAS_HOOKS|UNSTABLE) break;;
      BEHIND|DIRTY) echo "REFUSE: PR #$PR_NUM cannot be merged (mergeStateStatus=$mss: out of date or conflicting with '$base'). No auto-update, no override; PR left open." >&2
                    PR_REASON=PR_MERGE_REFUSED; return 12;;
      *) views=$((views+1))
         if [ "$views" -ge 3 ]; then
           echo "REFUSE: PR #$PR_NUM is not mergeable (mergeStateStatus=$mss: a required review or other protection is outstanding). Not bypassed; PR left open." >&2
           PR_REASON=PR_MERGE_REFUSED; return 12
         fi
         sleep "$pr_poll";;
    esac
  done
  if ! merge_output="$(_gh pr merge "$PR_NUM" "$mflag" --match-head-commit "$P" 2>&1)"; then
    echo "PR MERGE REFUSED by GitHub for PR #$PR_NUM (no override: no --admin, no --auto, no branch update); PR left open. gh says:" >&2
    printf '%s\n' "$merge_output" | sed -n '1,8p' | cut -c1-500 | tr -c '[:print:]\n' '?' >&2
    PR_REASON=PR_MERGE_REFUSED; return 12
  fi
  # gh exit 0 is NOT proof of a merge (a configured queue only enqueues): observe MERGED with the expected head first
  views=0
  while :; do
    res="$(_gh pr view "$PR_NUM" --json state,mergeStateStatus,headRefOid,mergeCommit 2>"$PR_TMP/err" | _pyj view)"
    read -r state mss vhead moid <<<"$res"
    if [ "$state" = MERGED ] && [ "$vhead" = "$P" ]; then break; fi
    views=$((views+1))
    if [ "$views" -ge 3 ]; then
      echo "REFUSE: 'gh pr merge' succeeded for PR #$PR_NUM but it is not MERGED (state=${state:-?}; a merge queue may have only enqueued it). Not reported as merged; use SM_MERGE_QUEUE=1 with a configured queue." >&2
      PR_REASON=PR_MERGE_REFUSED; return 12
    fi
    sleep "$pr_poll"
  done
  _pr_finish "$rb" "${moid#-}" "$P" || return "$?"
  return 0
}

# Optional second PR: ledger-only dirt left after the task merge (incl. its SUCCESS line) as ONE audit-only PR.
_pr_followup() {   # _pr_followup TASK -- never changes the (already successful) exit status
  local task="$1" msg sha rc=0
  msg="audit: ledgers after $task merge"
  sha="$("$LEDGER_LOCK" commit --repo "$repo" --message "$msg" "${ledger_ex[@]+"${ledger_ex[@]}"}")" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "WARNING: --audit-followup: could not commit the ledger-only dirt (bin/ledger-lock.py commit exit $rc); no audit PR." >&2; return 0
  fi
  if [ -z "$sha" ]; then echo "NOTE: --audit-followup: no ledger-only dirt after the merge; no audit PR." >&2; return 0; fi
  _pr_cycle "audit-$task" "$msg" ""
  rc=$?
  [ "$rc" -eq 0 ] || echo "WARNING: --audit-followup PR failed (exit $rc); the audit commit stays on local '$base' and rides the next PR." >&2
  return 0
}

_pr_main() {   # lock held; gate, BRANCH_MISMATCH, MERGE_HEAD and dirty checks already passed. Never returns.
  local task="${branch#sm/}" rc final_sha final_pr
  _pr_cycle "$task" "Merge $task (${checked_sha:0:12})" "$checked_sha"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    [ -z "$PR_REASON" ] || _append_ledger_or_warn "$PR_REASON" ""
    _release_lock
    exit "$rc"
  fi
  final_sha="$PR_MERGED_SHA"; final_pr="$PR_NUM"
  if ! _append_ledger_or_warn SUCCESS "$final_sha" "$final_pr"; then
    _release_lock
    echo "UNKNOWN: PR #$final_pr merged remotely as $final_sha, but its team event could not be recorded; not reporting completion." >&2
    exit 9
  fi
  [ "$audit_followup" != 1 ] || _pr_followup "$task"
  _release_lock
  echo "merged $branch -> $base via PR #$final_pr as $final_sha (origin/$base)"
  exit 0
}

_usage() {
  cat >&2 <<'EOF'
usage: merge-sequencer.sh --repo PATH --worktree PATH --branch NAME --base REF --checked-sha SHA
                           [--test CMD] [--allow PATH_OR_GLOB]... [--message MSG] [--wait-timeout SECONDS]
                           [--via-pr --hold-id ID [--summary TEXT] [--pr-timeout SECONDS] [--audit-followup]] [--direct]
       merge-sequencer.sh --selfcheck
       merge-sequencer.sh --repo PATH --worktree PATH --branch NAME --base REF --checked-sha SHA
                           --preflight-only
EOF
}

# ============================== --selfcheck ==============================
if [ "${1:-}" = "--selfcheck" ]; then
  fails=0
  t="$(mktemp -d)"
  trap 'rm -rf "$t"' EXIT

  MS="$SCRIPT_DIR/merge-sequencer.sh"
  ledger_default="$t/audit/merge-ledger.jsonl"
  lock_default="$t/state"
  export SM_LOOP_STATE="$lock_default"
  export SM_MERGE_LEDGER="$ledger_default"

  _ms() { bash "$MS" "$@"; }

  # ledger helper: count records matching branch+reason_code
  _ledger_count() {  # _ledger_count <branch> <reason_code>
    [ -f "$ledger_default" ] || { echo 0; return; }
    python3 -c '
import json, sys
branch, code = sys.argv[1], sys.argv[2]
n = 0
for line in open(sys.argv[3]):
    line = line.strip()
    if not line:
        continue
    r = json.loads(line)
    if r.get("branch") == branch and r.get("reason_code") == code:
        n += 1
print(n)
' "$1" "$2" "$ledger_default"
  }

  # setup_repo <suffix> -> prints "<origin_dir>|<primary_dir>"; both created under $t
  _setup_repo() {
    local n="$1"
    local origin="$t/origin-$n" primary="$t/primary-$n"
    git init -q --bare "$origin"
    git init -q -b main "$primary"
    git -C "$primary" config user.email t@t.com
    git -C "$primary" config user.name t
    echo "line1" > "$primary/file.txt"
    git -C "$primary" add -A
    git -C "$primary" commit -q -m init
    git -C "$primary" remote add origin "$origin"
    git -C "$primary" push -q -u origin main
    echo "$origin|$primary"
  }

  # ---- Test 1: clean successful merge + push ----
  IFS='|' read -r origin1 primary1 <<<"$(_setup_repo 1)"
  git -C "$primary1" worktree add -q "$t/wt1" -b sm/clean-success main
  echo "feature-a" >> "$t/wt1/file.txt"
  git -C "$t/wt1" commit -qam "feature a"
  sha1="$(git -C "$t/wt1" rev-parse HEAD)"
  main_before1="$(git -C "$primary1" rev-parse main)"
  out1="$(_ms --repo "$primary1" --worktree "$t/wt1" --branch sm/clean-success --base main --checked-sha "$sha1" --wait-timeout 5 2>&1)"
  rc1=$?
  [ "$rc1" -eq 0 ] || { echo "FAIL: clean success expected rc=0, got $rc1: $out1"; fails=1; }
  main_after1="$(git -C "$primary1" rev-parse main)"
  [ "$main_after1" != "$main_before1" ] || { echo "FAIL: clean success did not advance main"; fails=1; }
  origin_sha1="$(git --git-dir="$origin1" rev-parse main 2>/dev/null || echo "")"
  [ "$origin_sha1" = "$main_after1" ] || { echo "FAIL: origin not pushed to match primary main ($origin_sha1 != $main_after1)"; fails=1; }
  [ "$(_ledger_count sm/clean-success SUCCESS)" = "1" ] || { echo "FAIL: expected exactly one SUCCESS ledger record for sm/clean-success"; fails=1; }
  echo "$out1" | grep -qi "REMINDER.*plugin.json.*version" || { echo "FAIL: expected a pre-merge version/docs-sync REMINDER on a real merge: $out1"; fails=1; }

  # ---- Test 1b: --preflight-only never prints the pre-merge REMINDER (it's read-only and never merges) ----
  rc1b=0; out1b="$(_ms --repo "$primary1" --worktree "$t/wt1" --branch sm/clean-success --base main --checked-sha "$sha1" --preflight-only --wait-timeout 5 2>&1)" || rc1b=$?
  echo "$out1b" | grep -qi "REMINDER" && { echo "FAIL: --preflight-only must never print the pre-merge REMINDER (it never merges): $out1b"; fails=1; }

  # ---- Test 2: verify-gate refusal (dirty worktree) leaves main untouched ----
  IFS='|' read -r origin2 primary2 <<<"$(_setup_repo 2)"
  git -C "$primary2" worktree add -q "$t/wt2" -b sm/gate-refuse main
  echo "feature-b" >> "$t/wt2/file.txt"
  git -C "$t/wt2" commit -qam "feature b"
  sha2="$(git -C "$t/wt2" rev-parse HEAD)"
  echo "uncommitted" >> "$t/wt2/file.txt"   # dirty tree -> verify-gate.sh must refuse
  main_before2="$(git -C "$primary2" rev-parse main)"
  out2="$(_ms --repo "$primary2" --worktree "$t/wt2" --branch sm/gate-refuse --base main --checked-sha "$sha2" --wait-timeout 5 2>&1)"
  rc2=$?
  [ "$rc2" -eq 1 ] || { echo "FAIL: gate refusal expected rc=1, got $rc2: $out2"; fails=1; }
  echo "$out2" | grep -q "REFUSE" || { echo "FAIL: gate refusal output missing verbatim REFUSE text"; fails=1; }
  main_after2="$(git -C "$primary2" rev-parse main)"
  [ "$main_after2" = "$main_before2" ] || { echo "FAIL: main was touched despite gate refusal"; fails=1; }
  [ "$(_ledger_count sm/gate-refuse GATE_REFUSE)" = "1" ] || { echo "FAIL: expected exactly one GATE_REFUSE ledger record"; fails=1; }

  # ---- Test 2b: verify-gate refusal (stale checked-sha) also leaves main untouched ----
  IFS='|' read -r origin2b primary2b <<<"$(_setup_repo 2b)"
  git -C "$primary2b" worktree add -q "$t/wt2b" -b sm/stale-sha main
  echo "feature-c" >> "$t/wt2b/file.txt"
  git -C "$t/wt2b" commit -qam "feature c round 1"
  stale_sha="$(git -C "$t/wt2b" rev-parse HEAD)"
  echo "feature-c-more" >> "$t/wt2b/file.txt"
  git -C "$t/wt2b" commit -qam "feature c round 2"   # head moved past the checked sha
  main_before2b="$(git -C "$primary2b" rev-parse main)"
  out2b="$(_ms --repo "$primary2b" --worktree "$t/wt2b" --branch sm/stale-sha --base main --checked-sha "$stale_sha" --wait-timeout 5 2>&1)"
  rc2b=$?
  [ "$rc2b" -eq 1 ] || { echo "FAIL: stale-sha refusal expected rc=1, got $rc2b: $out2b"; fails=1; }
  echo "$out2b" | grep -q "head moved since checker verdict" || { echo "FAIL: stale-sha refusal missing expected verify-gate reason"; fails=1; }
  main_after2b="$(git -C "$primary2b" rev-parse main)"
  [ "$main_after2b" = "$main_before2b" ] || { echo "FAIL: main was touched despite stale-sha refusal"; fails=1; }

  # ---- Test 3: real git merge conflict -> exit 3, primary left clean at its pre-attempt HEAD ----
  IFS='|' read -r origin3 primary3 <<<"$(_setup_repo 3)"
  git -C "$primary3" worktree add -q "$t/wt3" -b sm/conflict main
  echo "conflict-A" > "$t/wt3/file.txt"
  git -C "$t/wt3" commit -qam "A"
  sha3="$(git -C "$t/wt3" rev-parse HEAD)"
  echo "conflict-B" > "$primary3/file.txt"
  git -C "$primary3" commit -qam "B"
  git -C "$primary3" push -q origin main
  before3="$(git -C "$primary3" rev-parse HEAD)"
  out3="$(_ms --repo "$primary3" --worktree "$t/wt3" --branch sm/conflict --base main --checked-sha "$sha3" --wait-timeout 5 2>&1)"
  rc3=$?
  [ "$rc3" -eq 3 ] || { echo "FAIL: merge conflict expected rc=3, got $rc3: $out3"; fails=1; }
  after3="$(git -C "$primary3" rev-parse HEAD)"
  [ "$before3" = "$after3" ] || { echo "FAIL: primary HEAD moved despite merge conflict ($before3 -> $after3)"; fails=1; }
  [ -z "$(git -C "$primary3" status --porcelain)" ] || { echo "FAIL: primary left dirty after merge conflict (no abort?)"; fails=1; }
  [ ! -e "$primary3/.git/MERGE_HEAD" ] || { echo "FAIL: MERGE_HEAD still present after conflict (merge not aborted)"; fails=1; }
  [ "$(_ledger_count sm/conflict MERGE_CONFLICT)" = "1" ] || { echo "FAIL: expected exactly one MERGE_CONFLICT ledger record"; fails=1; }

  # ---- Test 4: two concurrent invocations against two different branches -- exactly one proceeds
  # while the other waits then succeeds; both end up sequentially, correctly merged, no corruption ----
  IFS='|' read -r origin4 primary4 <<<"$(_setup_repo 4)"
  git -C "$primary4" worktree add -q "$t/wt4a" -b sm/conc-a main
  git -C "$primary4" worktree add -q "$t/wt4b" -b sm/conc-b main
  # separate, non-overlapping files -- two independent inserts at the same position in the SAME file
  # is a genuine content conflict in git even when non-adjacent in intent, so keep this test isolated
  # to the concurrency question (does the lock sequence them correctly?), not merge-conflict mechanics.
  echo "conc-a-line" > "$t/wt4a/file-a.txt"
  git -C "$t/wt4a" add file-a.txt
  git -C "$t/wt4a" commit -qam "a"
  echo "conc-b-line" > "$t/wt4b/file-b.txt"
  git -C "$t/wt4b" add file-b.txt
  git -C "$t/wt4b" commit -qam "b"
  sha4a="$(git -C "$t/wt4a" rev-parse HEAD)"
  sha4b="$(git -C "$t/wt4b" rev-parse HEAD)"
  (
    SM_LOOP_STATE="$SM_LOOP_STATE" SM_MERGE_LEDGER="$SM_MERGE_LEDGER" bash "$MS" \
      --repo "$primary4" --worktree "$t/wt4a" --branch sm/conc-a --base main --checked-sha "$sha4a" \
      --wait-timeout 20 > "$t/out4a.log" 2>&1
    echo $? > "$t/rc4a"
  ) &
  pid4a=$!
  (
    SM_LOOP_STATE="$SM_LOOP_STATE" SM_MERGE_LEDGER="$SM_MERGE_LEDGER" bash "$MS" \
      --repo "$primary4" --worktree "$t/wt4b" --branch sm/conc-b --base main --checked-sha "$sha4b" \
      --wait-timeout 20 > "$t/out4b.log" 2>&1
    echo $? > "$t/rc4b"
  ) &
  pid4b=$!
  wait "$pid4a" "$pid4b"
  rc4a="$(cat "$t/rc4a")"; rc4b="$(cat "$t/rc4b")"
  [ "$rc4a" = 0 ] && [ "$rc4b" = 0 ] || { echo "FAIL: concurrent merges did not both succeed (rc_a=$rc4a rc_b=$rc4b)"; echo "out-a: $(cat "$t/out4a.log")"; echo "out-b: $(cat "$t/out4b.log")"; fails=1; }
  [ -f "$primary4/file-a.txt" ] && grep -q "conc-a-line" "$primary4/file-a.txt" || { echo "FAIL: concurrent merge lost sm/conc-a's change"; fails=1; }
  [ -f "$primary4/file-b.txt" ] && grep -q "conc-b-line" "$primary4/file-b.txt" || { echo "FAIL: concurrent merge lost sm/conc-b's change"; fails=1; }
  origin4_main="$(git --git-dir="$origin4" rev-parse main 2>/dev/null || echo "")"
  primary4_main="$(git -C "$primary4" rev-parse main)"
  [ "$origin4_main" = "$primary4_main" ] || { echo "FAIL: origin main diverged from primary main after concurrent merges"; fails=1; }
  [ "$(_ledger_count sm/conc-a SUCCESS)" = "1" ] || { echo "FAIL: expected one SUCCESS record for sm/conc-a"; fails=1; }
  [ "$(_ledger_count sm/conc-b SUCCESS)" = "1" ] || { echo "FAIL: expected one SUCCESS record for sm/conc-b"; fails=1; }

  # ---- Test 5: a held lock past --wait-timeout produces a clean LOCK_TIMEOUT failure ----
  IFS='|' read -r origin5 primary5 <<<"$(_setup_repo 5)"
  git -C "$primary5" worktree add -q "$t/wt5" -b sm/lock-timeout main
  echo "feature-e" >> "$t/wt5/file.txt"
  git -C "$t/wt5" commit -qam "feature e"
  sha5="$(git -C "$t/wt5" rev-parse HEAD)"
  held_lock_root="$t/state5"
  mkdir -p "$held_lock_root/merge-sequencer.lock"   # simulate a lock already held by someone else
  main_before5="$(git -C "$primary5" rev-parse main)"
  start5=$SECONDS
  out5="$(SM_LOOP_STATE="$held_lock_root" SM_MERGE_LEDGER="$t/ledger5.jsonl" bash "$MS" \
    --repo "$primary5" --worktree "$t/wt5" --branch sm/lock-timeout --base main --checked-sha "$sha5" --wait-timeout 2 2>&1)"
  rc5=$?
  elapsed5=$((SECONDS - start5))
  [ "$rc5" -eq 5 ] || { echo "FAIL: lock timeout expected rc=5, got $rc5: $out5"; fails=1; }
  [ "$elapsed5" -ge 2 ] || { echo "FAIL: lock timeout returned too fast (elapsed=${elapsed5}s, wanted >=2s)"; fails=1; }
  [ "$elapsed5" -le 8 ] || { echo "FAIL: lock timeout took implausibly long (elapsed=${elapsed5}s)"; fails=1; }
  main_after5="$(git -C "$primary5" rev-parse main)"
  [ "$main_after5" = "$main_before5" ] || { echo "FAIL: main was touched despite lock timeout"; fails=1; }
  [ -f "$t/ledger5.jsonl" ] && grep -q '"reason_code": *"LOCK_TIMEOUT"' "$t/ledger5.jsonl" 2>/dev/null || \
    { grep -q '"reason_code":\s*"LOCK_TIMEOUT"' "$t/ledger5.jsonl" 2>/dev/null || { echo "FAIL: expected a LOCK_TIMEOUT ledger record"; fails=1; }; }
  # the lock we pre-created should still be sitting there untouched (no steal)
  [ -d "$held_lock_root/merge-sequencer.lock" ] || { echo "FAIL: pre-existing held lock was removed (should never be stolen)"; fails=1; }

  # ---- Test 6: lock file path does not collide with bin/caffeinate-guard.sh's own lock path ----
  ms_lock_path_form='${SM_LOOP_STATE:-.secondmate}/merge-sequencer.lock'
  cg_pidfile_path_form='${SM_CAFFEINATE_ROOT:-~/.secondmate-caffeinate}/guard.pid'
  cg_claimfile_path_form='${SM_CAFFEINATE_ROOT:-~/.secondmate-caffeinate}/.start.lock'
  [ "$ms_lock_path_form" != "$cg_pidfile_path_form" ] || { echo "FAIL: merge-sequencer lock path collides with caffeinate-guard pidfile path"; fails=1; }
  [ "$ms_lock_path_form" != "$cg_claimfile_path_form" ] || { echo "FAIL: merge-sequencer lock path collides with caffeinate-guard claimfile path"; fails=1; }
  grep -q '\$root/guard\.pid' "$SCRIPT_DIR/caffeinate-guard.sh" || { echo "FAIL: could not confirm caffeinate-guard.sh's own pidfile path (drifted?)"; fails=1; }
  grep -q '\$root/\.start\.lock' "$SCRIPT_DIR/caffeinate-guard.sh" || { echo "FAIL: could not confirm caffeinate-guard.sh's own claimfile path (drifted?)"; fails=1; }

  # ---- Test 7: malformed/malicious --branch is rejected before touching anything (usage error, exit 2) ----
  IFS='|' read -r origin7 primary7 <<<"$(_setup_repo 7)"
  git -C "$primary7" worktree add -q "$t/wt7" -b sm/inject-target main
  echo "x" >> "$t/wt7/file.txt"
  git -C "$t/wt7" commit -qam c
  sha7="$(git -C "$t/wt7" rev-parse HEAD)"
  before_ledger_lines="$(wc -l < "$ledger_default" 2>/dev/null || echo 0)"
  rc7=0
  out7="$(_ms --repo "$primary7" --worktree "$t/wt7" --branch 'sm/evil;rm -rf /' --base main --checked-sha "$sha7" --wait-timeout 5 2>&1)" || rc7=$?
  [ "$rc7" -eq 2 ] || { echo "FAIL: malicious branch name should be rejected with exit 2, got $rc7"; fails=1; }
  after_ledger_lines="$(wc -l < "$ledger_default" 2>/dev/null || echo 0)"
  [ "$before_ledger_lines" = "$after_ledger_lines" ] || { echo "FAIL: a rejected (usage-error) call still wrote to the ledger"; fails=1; }

  # ---- Test 8: lock/ledger defaults are anchored to --repo, NOT to the calling process's own ambient
  # CWD. This is the realistic invocation pattern this script exists for: a sub-agent-supervisor's natural
  # CWD is its OWN worktree (every maker launched via herdr runs with CWD set to its own worktree), while
  # --repo is the one thing every concurrent caller actually shares. SM_LOOP_STATE/SM_MERGE_LEDGER are left
  # UNSET here (unlike every other test above) so the script must compute its own --repo-anchored default
  # -- an env-var override would mask the exact bug this test regression-guards.
  IFS='|' read -r origin8 primary8 <<<"$(_setup_repo 8)"
  git -C "$primary8" worktree add -q "$t/wt8" -b sm/cwd-anchor main
  echo "feature-h" >> "$t/wt8/file.txt"
  git -C "$t/wt8" commit -qam "feature h"
  sha8="$(git -C "$t/wt8" rev-parse HEAD)"
  other_cwd="$t/elsewhere8"
  mkdir -p "$other_cwd"
  default_lock8="$primary8/.secondmate/merge-sequencer.lock"
  default_ledger8="$primary8/audit/merge-ledger.jsonl"
  bogus_lock8="$other_cwd/.secondmate/merge-sequencer.lock"
  mkdir -p "$default_lock8"   # simulate a sibling merge already in flight, at the CORRECT --repo-anchored path
  main_before8="$(git -C "$primary8" rev-parse main)"
  out8="$(cd "$other_cwd" && unset SM_LOOP_STATE SM_MERGE_LEDGER && bash "$MS" \
    --repo "$primary8" --worktree "$t/wt8" --branch sm/cwd-anchor --base main --checked-sha "$sha8" \
    --wait-timeout 2 2>&1)"
  rc8=$?
  [ "$rc8" -eq 5 ] || { echo "FAIL: different-CWD invocation targeting the same --repo expected LOCK_TIMEOUT (rc=5), got $rc8: $out8"; fails=1; }
  main_after8="$(git -C "$primary8" rev-parse main)"
  [ "$main_after8" = "$main_before8" ] || { echo "FAIL: different-CWD invocation proceeded past a lock it should have shared (main was touched) -- lock is NOT anchored to --repo"; fails=1; }
  [ ! -d "$bogus_lock8" ] || { echo "FAIL: a separate lock dir was created relative to the calling process's CWD instead of --repo (the exact bug being regression-tested)"; fails=1; }
  [ -d "$default_lock8" ] || { echo "FAIL: the pre-existing --repo-anchored lock was removed (should never be stolen)"; fails=1; }
  grep -q '"reason_code": *"LOCK_TIMEOUT"' "$default_ledger8" 2>/dev/null || { echo "FAIL: expected a LOCK_TIMEOUT record in the --repo-anchored default ledger ($default_ledger8)"; fails=1; }
  rm -rf "$default_lock8"

  # ---- Test 9: --branch must resolve to EXACTLY --checked-sha, the commit verify-gate.sh actually
  # reviewed in --worktree. A reviewed 'good' worktree/SHA plus a completely different, never-reviewed
  # --branch string must be refused (BRANCH_MISMATCH), not silently merged instead of the reviewed commit.
  IFS='|' read -r origin9 primary9 <<<"$(_setup_repo 9)"
  git -C "$primary9" worktree add -q "$t/wt9-good" -b sm/good main
  echo "good-content" >> "$t/wt9-good/file.txt"
  git -C "$t/wt9-good" commit -qam "good"
  good_sha9="$(git -C "$t/wt9-good" rev-parse HEAD)"
  git -C "$primary9" worktree add -q "$t/wt9-evil" -b sm/evil main
  echo "evil-content" >> "$t/wt9-evil/file2.txt"
  git -C "$t/wt9-evil" add file2.txt
  git -C "$t/wt9-evil" commit -qam "evil (never reviewed)"
  main_before9="$(git -C "$primary9" rev-parse main)"
  out9="$(_ms --repo "$primary9" --worktree "$t/wt9-good" --branch sm/evil --base main --checked-sha "$good_sha9" --wait-timeout 5 2>&1)"
  rc9=$?
  [ "$rc9" -eq 1 ] || { echo "FAIL: branch/checked-sha mismatch expected rc=1, got $rc9: $out9"; fails=1; }
  echo "$out9" | grep -q "does not match --checked-sha" || { echo "FAIL: branch mismatch output missing expected explanation"; fails=1; }
  main_after9="$(git -C "$primary9" rev-parse main)"
  [ "$main_after9" = "$main_before9" ] || { echo "FAIL: main was touched despite branch/checked-sha mismatch"; fails=1; }
  [ ! -f "$primary9/file2.txt" ] || { echo "FAIL: unreviewed 'evil' branch content landed on main -- the exact bug being regression-tested"; fails=1; }
  [ "$(_ledger_count sm/evil BRANCH_MISMATCH)" = "1" ] || { echo "FAIL: expected exactly one BRANCH_MISMATCH ledger record for sm/evil"; fails=1; }

  # ---- Test 10: a PRE-EXISTING, unrelated in-progress conflicted merge on --repo (e.g. a human's own
  # unresolved conflict resolution) must be detected and refused BEFORE this invocation's own git merge
  # ever runs -- and 'git merge --abort' must NEVER be called against a conflict this invocation didn't
  # start, since that would destroy state that was never this script's to touch.
  IFS='|' read -r origin10 primary10 <<<"$(_setup_repo 10)"
  git -C "$primary10" worktree add -q "$t/wt10" -b sm/precond main
  echo "feature-j" >> "$t/wt10/file.txt"
  git -C "$t/wt10" commit -qam "feature j"
  sha10="$(git -C "$t/wt10" rev-parse HEAD)"
  # simulate a human's own pre-existing, unrelated, unresolved conflict directly on primary10 -- this
  # invocation must never touch it.
  git -C "$primary10" checkout -qb human-side main
  echo "human-conflict" > "$primary10/file.txt"
  git -C "$primary10" commit -qam "human side"
  git -C "$primary10" checkout -q main
  echo "main-conflict" > "$primary10/file.txt"
  git -C "$primary10" commit -qam "main side"
  git -C "$primary10" merge --no-ff human-side -m "human's in-progress merge" >/dev/null 2>&1 || true
  git -C "$primary10" rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1 || { echo "FAIL: test setup did not produce a pre-existing MERGE_HEAD (fixture broken)"; fails=1; }
  merge_head_before10="$(git -C "$primary10" rev-parse MERGE_HEAD 2>/dev/null || echo "")"
  file_before10="$(cat "$primary10/file.txt" 2>/dev/null || echo "")"
  main_before10="$(git -C "$primary10" rev-parse main)"
  out10="$(_ms --repo "$primary10" --worktree "$t/wt10" --branch sm/precond --base main --checked-sha "$sha10" --wait-timeout 5 2>&1)"
  rc10=$?
  [ "$rc10" -eq 2 ] || { echo "FAIL: pre-existing unrelated conflict expected rc=2, got $rc10: $out10"; fails=1; }
  git -C "$primary10" rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1 || { echo "FAIL: pre-existing MERGE_HEAD was destroyed -- the exact bug being regression-tested"; fails=1; }
  merge_head_after10="$(git -C "$primary10" rev-parse MERGE_HEAD 2>/dev/null || echo "")"
  [ "$merge_head_after10" = "$merge_head_before10" ] || { echo "FAIL: pre-existing MERGE_HEAD changed ($merge_head_before10 -> $merge_head_after10)"; fails=1; }
  file_after10="$(cat "$primary10/file.txt" 2>/dev/null || echo "")"
  [ "$file_after10" = "$file_before10" ] || { echo "FAIL: pre-existing conflict markers were altered (merge --abort ran against a conflict this invocation didn't start)"; fails=1; }
  main_after10="$(git -C "$primary10" rev-parse main)"
  [ "$main_after10" = "$main_before10" ] || { echo "FAIL: main moved despite refusing on a pre-existing unrelated conflict"; fails=1; }

  # ---- Test 11: the DEFAULT invocation (no --repo-anchored lock/ledger override, no .gitignore entry
  # for .secondmate/ at all) on a genuinely clean repo must succeed -- the script's OWN lock directory
  # must never trip its OWN round-3 dirty-repo guard. This deliberately exercises the real default path
  # every other test above avoids by setting SM_LOOP_STATE outside the repo.
  IFS='|' read -r origin11 primary11 <<<"$(_setup_repo 11)"
  git -C "$primary11" worktree add -q "$t/wt11" -b sm/default-clean main
  echo "feature-k" >> "$t/wt11/file.txt"
  git -C "$t/wt11" commit -qam "feature k"
  sha11="$(git -C "$t/wt11" rev-parse HEAD)"
  [ -f "$primary11/.gitignore" ] && grep -q secondmate "$primary11/.gitignore" && { echo "FAIL: test fixture unexpectedly ignores .secondmate/ -- would mask the real bug"; fails=1; }
  main_before11="$(git -C "$primary11" rev-parse main)"
  out11="$(unset SM_LOOP_STATE SM_MERGE_LEDGER; bash "$MS" --repo "$primary11" --worktree "$t/wt11" --branch sm/default-clean --base main --checked-sha "$sha11" --wait-timeout 5 2>&1)"
  rc11=$?
  [ "$rc11" -eq 0 ] || { echo "FAIL: default invocation on a genuinely clean repo (no .secondmate/ .gitignore entry) expected rc=0, got $rc11: $out11"; fails=1; }
  main_after11="$(git -C "$primary11" rev-parse main)"
  [ "$main_after11" != "$main_before11" ] || { echo "FAIL: default invocation did not advance main despite claimed success"; fails=1; }
  [ ! -d "$primary11/.secondmate/merge-sequencer.lock" ] || { echo "FAIL: default lock directory left behind after success"; fails=1; }
  [ -f "$primary11/audit/merge-ledger.jsonl" ] || { echo "FAIL: expected the default (--repo-anchored) ledger at $primary11/audit/merge-ledger.jsonl"; fails=1; }
  grep -q '"reason_code": *"SUCCESS"' "$primary11/audit/merge-ledger.jsonl" 2>/dev/null || { echo "FAIL: expected a SUCCESS record in the default ledger"; fails=1; }

  # ---- Test 12: a ledger-write failure (the default ledger's directory colliding with a tracked
  # regular FILE, not a directory) must NOT fail an otherwise-successful merge+push -- but must print a
  # clear WARNING to stderr naming the ledger path, never silently vanish.
  IFS='|' read -r origin12 primary12 <<<"$(_setup_repo 12)"
  git -C "$primary12" worktree add -q "$t/wt12" -b sm/ledger-fail main
  echo "feature-l" >> "$t/wt12/file.txt"
  git -C "$t/wt12" commit -qam "feature l"
  sha12="$(git -C "$t/wt12" rev-parse HEAD)"
  # 'audit' is a tracked regular FILE, not a directory -- mkdir -p "$repo/audit" (the ledger's parent)
  # can never succeed, so the ledger append must fail while the merge/push themselves are unaffected.
  echo "not a directory" > "$primary12/audit"
  git -C "$primary12" add audit
  git -C "$primary12" commit -qam "add audit file (collides with default ledger dir)"
  main_before12="$(git -C "$primary12" rev-parse main)"
  lock_root12="$t/state12"   # keep the lock isolated/explicit so this test exercises ONLY the ledger failure
  # SM_MERGE_LEDGER must be explicitly unset (not just left at the outer harness's own override) so the
  # script computes its own --repo-anchored default -- otherwise this would silently write to
  # ledger_default instead of exercising the actual bug. (No comments inside the $(...) below -- bash 3.2
  # mis-parses an apostrophe inside a comment nested in a multi-line command substitution.)
  out12="$(
    export SM_LOOP_STATE="$lock_root12"
    unset SM_MERGE_LEDGER
    bash "$MS" --repo "$primary12" --worktree "$t/wt12" --branch sm/ledger-fail --base main --checked-sha "$sha12" --wait-timeout 5 2>&1
  )"
  rc12=$?
  [ "$rc12" -eq 0 ] || { echo "FAIL: a ledger-write failure must not fail an otherwise-successful merge, got rc=$rc12: $out12"; fails=1; }
  main_after12="$(git -C "$primary12" rev-parse main)"
  [ "$main_after12" != "$main_before12" ] || { echo "FAIL: main did not advance despite the merge/push being unaffected by the ledger failure"; fails=1; }
  echo "$out12" | grep -qi "WARNING" || { echo "FAIL: expected a WARNING about the ledger-write failure, got: $out12"; fails=1; }
  echo "$out12" | grep -q "merge-ledger.jsonl" || { echo "FAIL: WARNING should name the ledger path, got: $out12"; fails=1; }

  # ---- Test 13: the dirty-check's own-artifact exclusion must be EXACT-PATH, not basename. A legitimate
  # SM_LOOP_STATE override whose basename happens to be 'foo' must NEVER swallow a genuinely dirty,
  # completely unrelated TRACKED file living in a DIFFERENT 'foo/' directory that actually lives inside
  # the repo -- a basename-only exclusion (an earlier revision's bug) would incorrectly match it.
  IFS='|' read -r origin13 primary13 <<<"$(_setup_repo 13)"
  git -C "$primary13" worktree add -q "$t/wt13" -b sm/basename-collision main
  echo "feature-m" >> "$t/wt13/file.txt"
  git -C "$t/wt13" commit -qam "feature m"
  sha13="$(git -C "$t/wt13" rev-parse HEAD)"
  mkdir -p "$primary13/foo"
  echo "tracked" > "$primary13/foo/tracked.txt"
  git -C "$primary13" add foo/tracked.txt
  git -C "$primary13" commit -qam "add unrelated foo/ dir (inside the repo, nothing to do with the lock)"
  echo "real dirty change" >> "$primary13/foo/tracked.txt"
  lock_root13="$t/state13-root/foo"   # a legitimate override whose OWN basename also happens to be 'foo'
  main_before13="$(git -C "$primary13" rev-parse main)"
  out13="$(SM_LOOP_STATE="$lock_root13" bash "$MS" --repo "$primary13" --worktree "$t/wt13" --branch sm/basename-collision --base main --checked-sha "$sha13" --wait-timeout 5 2>&1)"
  rc13=$?
  [ "$rc13" -eq 2 ] || { echo "FAIL: real unrelated dirty content in a same-named 'foo/' dir must still refuse, got rc=$rc13: $out13"; fails=1; }
  main_after13="$(git -C "$primary13" rev-parse main)"
  [ "$main_after13" = "$main_before13" ] || { echo "FAIL: main was touched despite real unrelated dirty content being wrongly swallowed by a basename collision"; fails=1; }

  # ---- Test 14: two SEQUENTIAL successful merges against the SAME repo, both using the real DEFAULT
  # configuration (no env overrides, no pre-existing .gitignore for .secondmate/ or audit/). The second
  # must succeed exactly like the first, not be refused because of the first merge's own leftover
  # untracked audit/ ledger artifact (Bug B: only the lock was ever excluded, never the ledger).
  IFS='|' read -r origin14 primary14 <<<"$(_setup_repo 14)"
  git -C "$primary14" worktree add -q "$t/wt14a" -b sm/seq-a main
  echo "feature-n" >> "$t/wt14a/file.txt"
  git -C "$t/wt14a" commit -qam "feature n"
  sha14a="$(git -C "$t/wt14a" rev-parse HEAD)"
  out14a="$(unset SM_LOOP_STATE SM_MERGE_LEDGER; bash "$MS" --repo "$primary14" --worktree "$t/wt14a" --branch sm/seq-a --base main --checked-sha "$sha14a" --wait-timeout 5 2>&1)"
  rc14a=$?
  [ "$rc14a" -eq 0 ] || { echo "FAIL: first sequential default merge expected rc=0, got $rc14a: $out14a"; fails=1; }
  git -C "$primary14" worktree add -q "$t/wt14b" -b sm/seq-b main
  echo "feature-o" > "$t/wt14b/file2.txt"
  git -C "$t/wt14b" add file2.txt
  git -C "$t/wt14b" commit -qam "feature o"
  sha14b="$(git -C "$t/wt14b" rev-parse HEAD)"
  main_before14b="$(git -C "$primary14" rev-parse main)"
  out14b="$(unset SM_LOOP_STATE SM_MERGE_LEDGER; bash "$MS" --repo "$primary14" --worktree "$t/wt14b" --branch sm/seq-b --base main --checked-sha "$sha14b" --wait-timeout 5 2>&1)"
  rc14b=$?
  [ "$rc14b" -eq 0 ] || { echo "FAIL: second sequential default merge expected rc=0, got $rc14b: $out14b (first merge's own audit/ ledger artifact wrongly refused it)"; fails=1; }
  main_after14b="$(git -C "$primary14" rev-parse main)"
  [ "$main_after14b" != "$main_before14b" ] || { echo "FAIL: second sequential default merge did not advance main"; fails=1; }
  grep -q '"reason_code": *"SUCCESS"' "$primary14/audit/merge-ledger.jsonl" 2>/dev/null || { echo "FAIL: expected SUCCESS records in the default ledger after two sequential merges"; fails=1; }

  # ---- Test 15: PUSH_FAILED has real, automated regression coverage -- a bare origin with a rejecting
  # pre-receive hook makes 'git push' fail deterministically AFTER a genuinely successful local merge.
  IFS='|' read -r origin15 primary15 <<<"$(_setup_repo 15)"
  cat > "$origin15/hooks/pre-receive" <<'HOOKEOF'
#!/bin/sh
echo "rejected by pre-receive hook (test)" >&2
exit 1
HOOKEOF
  chmod +x "$origin15/hooks/pre-receive"
  git -C "$primary15" worktree add -q "$t/wt15" -b sm/push-fail main
  echo "feature-p" >> "$t/wt15/file.txt"
  git -C "$t/wt15" commit -qam "feature p"
  sha15="$(git -C "$t/wt15" rev-parse HEAD)"
  main_before15="$(git -C "$primary15" rev-parse main)"
  origin15_before="$(git --git-dir="$origin15" rev-parse main 2>/dev/null || echo "")"
  out15="$(_ms --repo "$primary15" --worktree "$t/wt15" --branch sm/push-fail --base main --checked-sha "$sha15" --wait-timeout 5 2>&1)"
  rc15=$?
  [ "$rc15" -eq 4 ] || { echo "FAIL: rejected push expected rc=4, got $rc15: $out15"; fails=1; }
  main_after15="$(git -C "$primary15" rev-parse main)"
  [ "$main_after15" != "$main_before15" ] || { echo "FAIL: local merge commit was not retained despite the push being rejected"; fails=1; }
  origin15_after="$(git --git-dir="$origin15" rev-parse main 2>/dev/null || echo "")"
  [ "$origin15_after" = "$origin15_before" ] || { echo "FAIL: origin main changed despite the push being rejected"; fails=1; }
  echo "$out15" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message in output, got: $out15"; fails=1; }
  [ "$(_ledger_count sm/push-fail PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record for sm/push-fail"; fails=1; }

  # ---- Test 16: --worktree must be an ACTUAL linked worktree of --repo (sharing --repo's
  # git-common-dir), never an independent clone -- an independent clone can pass verify-gate.sh's own
  # freshness check against its own STALE local refs (commit SHAs are portable across clones) while the
  # real merge lands into --repo's actual, newer state, silently bypassing the freshness guarantee.
  IFS='|' read -r origin16 primary16 <<<"$(_setup_repo 16)"
  git clone -q "$primary16" "$t/stale-clone16" >/dev/null 2>&1
  git -C "$t/stale-clone16" checkout -q -b sm/stale-feature main
  echo "feature-q" >> "$t/stale-clone16/file.txt"
  git -C "$t/stale-clone16" commit -qam "feature q (committed on top of a stale clone's own main)"
  sha16="$(git -C "$t/stale-clone16" rev-parse HEAD)"
  # Fetch that exact commit into $repo too, so it resolves there with the SAME SHA (round 3's own
  # branch-identity check must not be what refuses this -- this test isolates the git-common-dir issue
  # specifically; realistically the sub-agent-supervisor's branch is normally visible to the primary
  # checkout one way or another, which is exactly why the git-common-dir identity check, not branch
  # resolvability, is the only thing standing between this and a silent bypass).
  git -C "$primary16" fetch -q "$t/stale-clone16" sm/stale-feature:sm/stale-feature
  # $repo's REAL main advances independently, with an unrelated, NON-CONFLICTING change the stale
  # clone above never fetched and knows nothing about.
  echo "unrelated-real-advance" >> "$primary16/other-file.txt"
  git -C "$primary16" add other-file.txt
  git -C "$primary16" commit -qam "real main genuinely advances, unrelated to the stale clone"
  git -C "$primary16" push -q origin main
  main_before16="$(git -C "$primary16" rev-parse main)"
  origin16_before="$(git --git-dir="$origin16" rev-parse main 2>/dev/null || echo "")"
  out16="$(_ms --repo "$primary16" --worktree "$t/stale-clone16" --branch sm/stale-feature --base main --checked-sha "$sha16" --wait-timeout 5 2>&1)"
  rc16=$?
  [ "$rc16" -eq 2 ] || { echo "FAIL: an independent clone passed as --worktree should be refused with rc=2, got $rc16: $out16"; fails=1; }
  echo "$out16" | grep -qi "not a linked worktree" || { echo "FAIL: expected a clear 'not a linked worktree' explanation, got: $out16"; fails=1; }
  echo "$out16" | grep -qi "PASS:\|REFUSE:" && { echo "FAIL: verify-gate.sh appears to have been reached at all -- the git-common-dir check must refuse BEFORE calling it, got: $out16"; fails=1; }
  main_after16="$(git -C "$primary16" rev-parse main)"
  [ "$main_after16" = "$main_before16" ] || { echo "FAIL: main was touched despite --worktree being an independent, stale clone (the exact bug being regression-tested)"; fails=1; }
  origin16_after="$(git --git-dir="$origin16" rev-parse main 2>/dev/null || echo "")"
  [ "$origin16_after" = "$origin16_before" ] || { echo "FAIL: origin main changed despite --worktree being an independent, stale clone"; fails=1; }

  # ---- Test 17: a 'git merge' failure that is NOT a real content conflict (e.g. a repo-configured
  # pre-merge-commit policy hook rejecting it) must be classified as MERGE_REJECTED, not MERGE_CONFLICT
  # -- 'git ls-files -u' (no unmerged paths) is the ground truth distinguishing the two. Still aborts
  # cleanly and leaves $repo unchanged either way.
  IFS='|' read -r origin17 primary17 <<<"$(_setup_repo 17)"
  git -C "$primary17" worktree add -q "$t/wt17" -b sm/hook-reject main
  echo "feature-r" >> "$t/wt17/file.txt"
  git -C "$t/wt17" commit -qam "feature r"
  sha17="$(git -C "$t/wt17" rev-parse HEAD)"
  mkdir -p "$primary17/.git/hooks"
  cat > "$primary17/.git/hooks/pre-merge-commit" <<'HOOKEOF'
#!/bin/sh
echo "REJECTED BY POLICY: sign-off required (test hook)" >&2
exit 1
HOOKEOF
  chmod +x "$primary17/.git/hooks/pre-merge-commit"
  before17="$(git -C "$primary17" rev-parse HEAD)"
  out17="$(_ms --repo "$primary17" --worktree "$t/wt17" --branch sm/hook-reject --base main --checked-sha "$sha17" --wait-timeout 5 2>&1)"
  rc17=$?
  [ "$rc17" -eq 3 ] || { echo "FAIL: pre-merge-commit hook rejection expected rc=3, got $rc17: $out17"; fails=1; }
  echo "$out17" | grep -qi "MERGE REJECTED" || { echo "FAIL: expected MERGE REJECTED framing (not generic conflict), got: $out17"; fails=1; }
  echo "$out17" | grep -q "REJECTED BY POLICY" || { echo "FAIL: expected the hook's own policy message to appear verbatim, got: $out17"; fails=1; }
  after17="$(git -C "$primary17" rev-parse HEAD)"
  [ "$before17" = "$after17" ] || { echo "FAIL: primary HEAD moved despite hook rejection"; fails=1; }
  [ -z "$(git -C "$primary17" status --porcelain)" ] || { echo "FAIL: primary left dirty after hook rejection (no abort?)"; fails=1; }
  [ ! -e "$primary17/.git/MERGE_HEAD" ] || { echo "FAIL: MERGE_HEAD still present after hook rejection (merge not aborted)"; fails=1; }
  [ "$(_ledger_count sm/hook-reject MERGE_REJECTED)" = "1" ] || { echo "FAIL: expected exactly one MERGE_REJECTED ledger record"; fails=1; }
  [ "$(_ledger_count sm/hook-reject MERGE_CONFLICT)" = "0" ] || { echo "FAIL: a hook rejection must NOT be logged as MERGE_CONFLICT -- the whole point of the closed-enum distinction"; fails=1; }

  # ---- Test 18: (P1) genuine push race recovers successfully within budget, leaving both changes on main ----
  IFS='|' read -r origin18 primary18 <<<"$(_setup_repo 18)"
  git -C "$primary18" worktree add -q "$t/wt18" -b sm/push-race-recover main
  echo "feature-race" >> "$t/wt18/file.txt"
  git -C "$t/wt18" commit -qam "feature race"
  sha18="$(git -C "$t/wt18" rev-parse HEAD)"
  main_before18="$(git -C "$primary18" rev-parse main)"
  # Prime origin with a concurrent push to create a real fast-forward race
  git -C "$primary18" fetch origin >/dev/null 2>&1
  # Create another commit on origin that will race with our push
  # CRITICAL: use a different file so there's no content conflict during recovery merge
  git -C "$primary18" checkout -q -b temp-race main
  echo "temp-race-commit" > "$primary18/race-file.txt"
  git -C "$primary18" add race-file.txt
  git -C "$primary18" commit -qam "temp race commit"
  git -C "$primary18" push -q origin temp-race:main
  # Switch back to main before calling merge-sequencer.sh
  git -C "$primary18" checkout -q main
  # Now our invocation fetches, then we do a second push that will be a race
  out18="$(_ms --repo "$primary18" --worktree "$t/wt18" --branch sm/push-race-recover --base main --checked-sha "$sha18" --wait-timeout 5 2>&1)"
  rc18=$?
  [ "$rc18" -eq 0 ] || { echo "FAIL: push-race recovery expected rc=0, got $rc18: $out18"; fails=1; }
  main_after18="$(git -C "$primary18" rev-parse main)"
  # Both changes must be present on main - verify by checking the commit messages
  [ "$(git -C "$primary18" log --oneline -n 5 | grep -c 'temp race commit')" = "1" ] || { echo "FAIL: origin's temp race commit missing from main"; fails=1; }
  [ "$(git -C "$primary18" log --oneline -n 5 | grep -c 'feature race')" = "1" ] || { echo "FAIL: our feature race commit missing from main"; fails=1; }
  # Verify PUSH_RACE_RECOVERED ledger record
  [ "$(_ledger_count sm/push-race-recover PUSH_RACE_RECOVERED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_RACE_RECOVERED ledger record"; fails=1; }
  # Verify recovery commit message appears in git log
  recovery_line=$(git -C "$primary18" log --oneline | grep "merge-sequencer: race recovery")
  if [ -z "$recovery_line" ]; then
    echo "FAIL: expected a recovery-merge commit message in git log (not found)" >&2
    echo "DEBUG: git log -n 10:" >&2
    git -C "$primary18" log --oneline -n 10 >&2
    fails=1
  fi
  origin18_main="$(git --git-dir="$origin18" rev-parse main 2>/dev/null || echo "")"
  [ "$origin18_main" = "$main_after18" ] || { echo "FAIL: origin main diverged from primary main after race recovery"; fails=1; }

  # ---- Test 19: (P1) push-race exhausts all 3 attempts (persistent, genuine race signature on
  # every attempt) -> PUSH_RACE_EXHAUSTED, exit 4. Uses a fake 'git' shim (not a pre-receive hook --
  # a hook rejection must NEVER be classified as a race, see Test 20) prepended to PATH so every
  # 'git push origin main' call deterministically fails with a real race-shaped message, regardless
  # of attempt number -- this exercises the implementation's own bounded-3-attempts loop exhausting,
  # not any fixture timing. The shim must correctly skip a leading '-C <dir>' (this file always calls
  # git as 'git -C "$repo" push origin "$base"') and match on the ACTUAL pushed ref ($base, i.e.
  # 'main'), not the branch name -- an earlier revision of this test matched on the branch name and
  # never intercepted anything, since the branch name is never what gets pushed.
  IFS='|' read -r origin19 primary19 <<<"$(_setup_repo 19)"
  git -C "$primary19" worktree add -q "$t/wt19" -b sm/push-race-exhaust main
  echo "feature-exhaust" >> "$t/wt19/file.txt"
  git -C "$t/wt19" commit -qam "feature exhaust"
  sha19="$(git -C "$t/wt19" rev-parse HEAD)"
  main_before19="$(git -C "$primary19" rev-parse main)"
  # Give origin ONE genuine, real advance the primary repo doesn't have yet (via a separate clone,
  # never through $primary19), so the recovery loop's fetch+merge has real content to merge on its
  # first attempt (producing an actual, distinctive recovery commit) rather than finding origin
  # identical to what it already has -- a merge with truly nothing to merge is always a no-op
  # ("Already up to date"), even with --no-ff, and would never produce a commit at all.
  # Clone the PRIMARY checkout (has 'main' actually checked out), not the bare origin -- a bare
  # repo's HEAD symref can be stale/nonexistent after its first push (it doesn't auto-follow
  # whatever branch was pushed), which silently produces an empty, branch-less clone. Then
  # explicitly repoint the clone's 'origin' remote at the REAL shared bare origin19 -- cloning
  # from primary19 makes the clone's own 'origin' default to primary19 itself, which would refuse
  # a push to its currently-checked-out branch.
  # A separate, non-overlapping file -- touching file.txt (which the feature branch also modifies)
  # would create a genuine content conflict, not the clean divergence this test needs.
  git clone -q "$primary19" "$t/other-clone19" >/dev/null 2>&1
  git -C "$t/other-clone19" remote set-url origin "$origin19"
  echo "someone-else-raced-ahead" > "$t/other-clone19/other-file-19.txt"
  git -C "$t/other-clone19" add other-file-19.txt
  git -C "$t/other-clone19" commit -qam "a genuinely unrelated concurrent advance"
  git -C "$t/other-clone19" push -q origin main
  origin19_before="$(git --git-dir="$origin19" rev-parse main 2>/dev/null || echo "")"
  fake_git_dir19="$t/fake-git-19"
  mkdir -p "$fake_git_dir19"
  real_git_path19="$(command -v git)"
  cat > "$fake_git_dir19/git" <<GITSHIM
#!/usr/bin/env bash
real_git="$real_git_path19"
args=("\$@")
i=0
sub=""
while [ \$i -lt \${#args[@]} ]; do
  case "\${args[\$i]}" in
    -C) i=\$((i+2));;
    *) sub="\${args[\$i]}"; break;;
  esac
done
if [ "\$sub" = "push" ]; then
  echo "! [rejected]  main -> main (fetch first)" >&2
  echo "hint: Updates were rejected because the tip of your current branch is behind" >&2
  echo "hint: its remote counterpart. Integrate the remote changes before pushing again." >&2
  exit 1
fi
exec "\$real_git" "\$@"
GITSHIM
  chmod +x "$fake_git_dir19/git"
  out19="$(PATH="$fake_git_dir19:$PATH" _ms --repo "$primary19" --worktree "$t/wt19" --branch sm/push-race-exhaust --base main --checked-sha "$sha19" --wait-timeout 5 2>&1)"
  rc19=$?
  [ "$rc19" -eq 4 ] || { echo "FAIL: push-race exhausted expected rc=4, got $rc19: $out19"; fails=1; }
  main_after19="$(git -C "$primary19" rev-parse main)"
  [ "$main_after19" != "$main_before19" ] || { echo "FAIL: local merge commit not retained on push exhaustion"; fails=1; }
  origin19_after="$(git --git-dir="$origin19" rev-parse main 2>/dev/null || echo "")"
  [ "$origin19_after" = "$origin19_before" ] || { echo "FAIL: origin main moved despite push being rejected on every attempt"; fails=1; }
  if [ "$(_ledger_count sm/push-race-exhaust PUSH_RACE_EXHAUSTED)" != "1" ]; then
    echo "FAIL: expected exactly one PUSH_RACE_EXHAUSTED ledger record" >&2
    fails=1
  fi
  # Captured to a variable, then matched with bash's own '[[ == *pattern* ]]' -- no subprocess, no
  # pipe. A live 'git log | grep -q' pipe lets grep exit the instant it finds a match (always the
  # newest/first commit here), which can SIGPIPE-kill git before it finishes writing under 'set -o
  # pipefail' (line 44), making the pipeline report failure despite a real match. A 'printf | grep
  # -q' on the captured variable is NOT a full fix either -- a large enough string reproduces the
  # exact same SIGPIPE for the exact same reason (verified directly: ~200KB reliably triggers it).
  # Same bug class this repo already fixed once in bin/plan-committee.sh's collision guard --
  # eliminate the pipe entirely, don't narrow the race or shrink the payload.
  log19="$(git -C "$primary19" log --oneline)"
  if [[ "$log19" != *"merge-sequencer: race recovery"* ]]; then
    echo "FAIL: expected at least one recovery-merge commit message in git log" >&2
    fails=1
  fi

  # ---- Test 20: (P1) CRITICAL negative test - pre-receive hook rejection must NOT be classified as race ----
  # Reuse test 15's fixture: a bare origin with a rejecting pre-receive hook
  IFS='|' read -r origin20 primary20 <<<"$(_setup_repo 20)"
  cat > "$origin20/hooks/pre-receive" <<'HOOKEOF'
#!/bin/sh
echo "rejected by pre-receive hook (test)" >&2
exit 1
HOOKEOF
  chmod +x "$origin20/hooks/pre-receive"
  git -C "$primary20" worktree add -q "$t/wt20" -b sm/push-fail-20 main
  echo "feature-p20" >> "$t/wt20/file.txt"
  git -C "$t/wt20" commit -qam "feature p20"
  sha20="$(git -C "$t/wt20" rev-parse HEAD)"
  main_before20="$(git -C "$primary20" rev-parse main)"
  origin20_before="$(git --git-dir="$origin20" rev-parse main 2>/dev/null || echo "")"
  out20="$(_ms --repo "$primary20" --worktree "$t/wt20" --branch sm/push-fail-20 --base main --checked-sha "$sha20" --wait-timeout 5 2>&1)"
  rc20=$?
  [ "$rc20" -eq 4 ] || { echo "FAIL: rejected push (hook) expected rc=4, got $rc20: $out20"; fails=1; }
  main_after20="$(git -C "$primary20" rev-parse main)"
  [ "$main_after20" != "$main_before20" ] || { echo "FAIL: local merge commit was not retained despite the push being rejected"; fails=1; }
  origin20_after="$(git --git-dir="$origin20" rev-parse main 2>/dev/null || echo "")"
  [ "$origin20_after" = "$origin20_before" ] || { echo "FAIL: origin main changed despite the push being rejected"; fails=1; }
  echo "$out20" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message in output, got: $out20"; fails=1; }
  # CRITICAL: must NOT be PUSH_RACE_* -- must be exactly PUSH_FAILED
  [ "$(_ledger_count sm/push-fail-20 PUSH_RACE_RECOVERED)" = "0" ] || { echo "FAIL: hook rejection was wrongly classified as PUSH_RACE_RECOVERED"; fails=1; }
  [ "$(_ledger_count sm/push-fail-20 PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: hook rejection was wrongly classified as PUSH_RACE_EXHAUSTED"; fails=1; }
  [ "$(_ledger_count sm/push-fail-20 PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record for hook rejection"; fails=1; }
  # Verify NO recovery-merge commit exists (hook rejection should not trigger any retry).
  # Captured + matched with '[[ == * ]]', no pipe -- see Test 19's identical comment for why
  # even a captured-variable pipe to grep -q is unsafe (SIGPIPE under pipefail) for large input.
  log20="$(git -C "$primary20" log --oneline)"
  [[ "$log20" == *"merge-sequencer: race recovery"* ]] && { echo "FAIL: hook rejection wrongly triggered a recovery-merge commit (retry should NOT have happened)"; fails=1; } || true

  # ---- Test 21: (P1) recovery merge itself conflicts -> escalate, main left at state after FIRST merge ----
  IFS='|' read -r origin21 primary21 <<<"$(_setup_repo 21)"
  git -C "$primary21" worktree add -q "$t/wt21" -b sm/push-race-conflict main
  echo "feature-conflict" >> "$t/wt21/file.txt"
  git -C "$t/wt21" commit -qam "feature conflict"
  sha21="$(git -C "$t/wt21" rev-parse HEAD)"
  main_before21="$(git -C "$primary21" rev-parse main)"
  # Make origin advance with conflicting changes to force recovery merge conflict
  git -C "$primary21" fetch origin >/dev/null 2>&1
  # Create conflicting changes on origin - use SAME file to ensure conflict
  git -C "$primary21" checkout -q -b conflict-race main
  echo "conflict-on-origin" >> "$primary21/file.txt"
  git -C "$primary21" commit -qam "origin conflict commit"
  git -C "$primary21" push -q origin conflict-race:main
  # Switch back to main before calling merge-sequencer.sh
  git -C "$primary21" checkout -q main
  out21="$(_ms --repo "$primary21" --worktree "$t/wt21" --branch sm/push-race-conflict --base main --checked-sha "$sha21" --wait-timeout 5 2>&1)"
  rc21=$?
  # After 3 exhausted attempts, should escalate with exit 4 (PUSH_RACE_EXHAUSTED logic)
  [ "$rc21" -eq 4 ] || { echo "FAIL: recovery merge conflict exhaustion expected rc=4, got $rc21: $out21"; fails=1; }
  main_after21="$(git -C "$primary21" rev-parse main)"
  # The FIRST (original) merge should still be present on main
  [ "$main_after21" != "$main_before21" ] || { echo "FAIL: main not advanced despite first merge landing"; fails=1; }
  # Verify the conflict resolution marker is the FIRST merge (not corrupted by failed recovery).
  # Captured + matched with '[[ == * ]]' in both checks below, no pipe at all -- see Test 19's
  # identical comment for why even a captured-variable pipe to grep -q is unsafe for large input.
  log21="$(git -C "$primary21" log --oneline)"
  [[ "$log21" == *"feature conflict"* ]] || { echo "FAIL: first merge's feature conflict commit missing from main"; fails=1; }
  # Verify no recovery merge commit for conflict case (failed on first attempt, no retries)
  [[ "$log21" == *"merge-sequencer: race recovery"* ]] && { echo "FAIL: conflict case should not have recovery commits"; fails=1; } || true
  [ "$(_ledger_count sm/push-race-conflict PUSH_RACE_EXHAUSTED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_RACE_EXHAUSTED ledger record for recovery conflict"; fails=1; }

  # ---- Test 22: (P2) --preflight-only with clean merge (no conflict) -> exit 6, zero side effects ----
  IFS='|' read -r origin22 primary22 <<<"$(_setup_repo 22)"
  git -C "$primary22" worktree add -q "$t/wt22" -b sm/preflight-clean main
  echo "feature-preflight" >> "$t/wt22/file.txt"
  git -C "$t/wt22" commit -qam "feature preflight clean"
  sha22="$(git -C "$t/wt22" rev-parse HEAD)"
  main_before22="$(git -C "$primary22" rev-parse main)"
  lock_dir22="$primary22/.secondmate/merge-sequencer.lock"
  # Count ledger entries before preflight
  ledger_lines_before=$(wc -l < "$ledger_default" 2>/dev/null || echo 0)
  out22="$(_ms --repo "$primary22" --worktree "$t/wt22" --branch sm/preflight-clean --base main --checked-sha "$sha22" --preflight-only --wait-timeout 5 2>&1)"
  rc22=$?
  [ "$rc22" -eq 8 ] || { echo "FAIL: preflight clean expected rc=8, got $rc22: $out22"; fails=1; }
  echo "$out22" | grep -qi "preflight.*clean\|no conflict\|clean" || { echo "FAIL: expected a clean/no-conflict message, got: $out22"; fails=1; }
  # Zero side effects: no lock dir, no merge commit, no ledger entry
  [ ! -d "$lock_dir22" ] || { echo "FAIL: preflight clean created lock directory (should be read-only)"; fails=1; }
  main_after22="$(git -C "$primary22" rev-parse main)"
  [ "$main_after22" = "$main_before22" ] || { echo "FAIL: preflight clean advanced main when it should be read-only"; fails=1; }
  # Check ledger wasn't modified during preflight
  ledger_lines_after=$(wc -l < "$ledger_default" 2>/dev/null || echo 0)
  [ "$ledger_lines_after" = "$ledger_lines_before" ] || { echo "FAIL: preflight clean wrote to ledger (should be read-only, lines before=$ledger_lines_before after=$ledger_lines_after)"; fails=1; }
  [ ! -e "$primary22/.git/MERGE_HEAD" ] || { echo "FAIL: preflight clean left MERGE_HEAD (should be read-only)"; fails=1; }
  [ -z "$(git -C "$primary22" status --porcelain 2>/dev/null)" ] || { echo "FAIL: preflight clean left repo dirty (should be read-only)"; fails=1; }

  # ---- Test 23: (P2) --preflight-only with conflict -> exit 6 (conflict), no side effects ----
  # git merge-tree --write-tree exits 1 on conflict -> we map to exit 6 for --preflight-only conflict
  IFS='|' read -r origin23 primary23 <<<"$(_setup_repo 23)"
  git -C "$primary23" worktree add -q "$t/wt23" -b sm/preflight-conflict main
  echo "conflict-A" > "$t/wt23/file.txt"
  git -C "$t/wt23" commit -qam "A (branch conflict)"
  sha23="$(git -C "$t/wt23" rev-parse HEAD)"
  echo "conflict-B" > "$primary23/file.txt"
  git -C "$primary23" commit -qam "B (main conflict)"
  git -C "$primary23" push -q origin main
  main_before23="$(git -C "$primary23" rev-parse main)"
  out23="$(_ms --repo "$primary23" --worktree "$t/wt23" --branch sm/preflight-conflict --base main --checked-sha "$sha23" --preflight-only --wait-timeout 5 2>&1)"
  rc23=$?
  [ "$rc23" -eq 6 ] || { echo "FAIL: preflight conflict expected rc=6, got $rc23: $out23"; fails=1; }
  echo "$out23" | grep -qi "conflict\|stale\|merge origin.*base.*branch" || { echo "FAIL: expected a conflict message with actionable advice, got: $out23"; fails=1; }
  # Zero side effects even for conflict
  lock_dir23="$primary23/.secondmate/merge-sequencer.lock"
  [ ! -d "$lock_dir23" ] || { echo "FAIL: preflight conflict created lock directory (should be read-only)"; fails=1; }
  main_after23="$(git -C "$primary23" rev-parse main)"
  [ "$main_after23" = "$main_before23" ] || { echo "FAIL: preflight conflict advanced main when it should be read-only"; fails=1; }
  [ ! -e "$primary23/.git/MERGE_HEAD" ] || { echo "FAIL: preflight conflict left MERGE_HEAD (should be read-only, never merges)"; fails=1; }

  # ---- Test 24: (P2) --preflight-only normal happy path validation ----
  IFS='|' read -r origin24 primary24 <<<"$(_setup_repo 24)"
  git -C "$primary24" worktree add -q "$t/wt24" -b sm/preflight-normal main
  echo "feature-normal" >> "$t/wt24/file.txt"
  git -C "$t/wt24" commit -qam "feature normal"
  sha24="$(git -C "$t/wt24" rev-parse HEAD)"
  # Verify normal success path
  out24="$(_ms --repo "$primary24" --worktree "$t/wt24" --branch sm/preflight-normal --base main --checked-sha "$sha24" --preflight-only --wait-timeout 5 2>&1)"
  rc24=$?
  [ "$rc24" -eq 8 ] || { echo "FAIL: preflight normal clean expected rc=8, got $rc24: $out24"; fails=1; }
  echo "$out24" | grep -qi "preflight.*clean\|no conflict" || { echo "FAIL: expected a clean/no-conflict message for preflight normal, got: $out24"; fails=1; }

  # ---- Test 25: (P1) CRITICAL negative test -- a hook rejection whose OWN message happens to
  # contain a race keyword ("behind") must still be PUSH_FAILED, never retried as a race. A real
  # hook's message is admin-authored, arbitrary text; classifying by keyword presence alone would
  # retry a permanent policy rejection forever. Reuses the real-hook fixture pattern from Test
  # 17/20 (not the fake shim -- this needs git's OWN real "remote: "/"[remote rejected]" framing).
  IFS='|' read -r origin25 primary25 <<<"$(_setup_repo 25)"
  cat > "$origin25/hooks/pre-receive" <<'HOOKEOF'
#!/bin/sh
echo "rejected because branch is behind policy" >&2
exit 1
HOOKEOF
  chmod +x "$origin25/hooks/pre-receive"
  git -C "$primary25" worktree add -q "$t/wt25" -b sm/hook-behind-collision main
  echo "feature-p25" >> "$t/wt25/file.txt"
  git -C "$t/wt25" commit -qam "feature p25"
  sha25="$(git -C "$t/wt25" rev-parse HEAD)"
  main_before25="$(git -C "$primary25" rev-parse main)"
  out25="$(_ms --repo "$primary25" --worktree "$t/wt25" --branch sm/hook-behind-collision --base main --checked-sha "$sha25" --wait-timeout 5 2>&1)"
  rc25=$?
  [ "$rc25" -eq 4 ] || { echo "FAIL: hook rejection containing 'behind' expected rc=4, got $rc25: $out25"; fails=1; }
  main_after25="$(git -C "$primary25" rev-parse main)"
  [ "$main_after25" != "$main_before25" ] || { echo "FAIL: local merge commit was not retained despite the push being rejected"; fails=1; }
  echo "$out25" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message, got: $out25"; fails=1; }
  # The whole point of this test: must be PUSH_FAILED, NOT retried into PUSH_RACE_EXHAUSTED,
  # despite the hook's own message containing the word "behind" (in the race regex).
  [ "$(_ledger_count sm/hook-behind-collision PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record (hook message collided with a race keyword)"; fails=1; }
  [ "$(_ledger_count sm/hook-behind-collision PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: hook rejection containing 'behind' was wrongly retried and classified as PUSH_RACE_EXHAUSTED -- the exact keyword-collision bug this test guards"; fails=1; }
  [ "$(_ledger_count sm/hook-behind-collision PUSH_RACE_RECOVERED)" = "0" ] || { echo "FAIL: hook rejection containing 'behind' was wrongly classified as PUSH_RACE_RECOVERED"; fails=1; }
  log25="$(git -C "$primary25" log --oneline)"
  [[ "$log25" != *"merge-sequencer: race recovery"* ]] || { echo "FAIL: hook rejection containing 'behind' wrongly triggered a recovery-merge commit"; fails=1; }

  # ---- Test 26: (P1) exhaustion performs EXACTLY 3 total push attempts (1 initial + 2 retries),
  # never a 4th. The fake shim below counts every real 'push' invocation it intercepts by
  # appending one line per call to a counter file. ----
  IFS='|' read -r origin26 primary26 <<<"$(_setup_repo 26)"
  git -C "$primary26" worktree add -q "$t/wt26" -b sm/push-race-count main
  echo "feature-count" >> "$t/wt26/file.txt"
  git -C "$t/wt26" commit -qam "feature count"
  sha26="$(git -C "$t/wt26" rev-parse HEAD)"
  counter26="$t/push-attempt-counter-26"
  : > "$counter26"
  fake_git_dir26="$t/fake-git-26"
  mkdir -p "$fake_git_dir26"
  real_git_path26="$(command -v git)"
  cat > "$fake_git_dir26/git" <<GITSHIM
#!/usr/bin/env bash
real_git="$real_git_path26"
args=("\$@")
i=0
sub=""
while [ \$i -lt \${#args[@]} ]; do
  case "\${args[\$i]}" in
    -C) i=\$((i+2));;
    *) sub="\${args[\$i]}"; break;;
  esac
done
if [ "\$sub" = "push" ]; then
  echo "attempt" >> "$counter26"
  echo "! [rejected]  main -> main (fetch first)" >&2
  exit 1
fi
exec "\$real_git" "\$@"
GITSHIM
  chmod +x "$fake_git_dir26/git"
  out26="$(PATH="$fake_git_dir26:$PATH" _ms --repo "$primary26" --worktree "$t/wt26" --branch sm/push-race-count --base main --checked-sha "$sha26" --wait-timeout 5 2>&1)"
  rc26=$?
  [ "$rc26" -eq 4 ] || { echo "FAIL: push-race count test expected rc=4, got $rc26: $out26"; fails=1; }
  attempt_count26="$(wc -l < "$counter26" | tr -d ' ')"
  [ "$attempt_count26" = "3" ] || { echo "FAIL: expected exactly 3 total push attempts (1 initial + 2 retries), got $attempt_count26"; fails=1; }

  # ---- Test 27: (P1) a hook rejection with a LARGE message (well over a pipe buffer) must still
  # be correctly classified as PUSH_FAILED, never PUSH_RACE_EXHAUSTED -- proves the classifier's
  # own bash-native '[[ =~ ]]'/'[[ == * ]]' matching (no subprocess, no pipe) is genuinely immune
  # to the SIGPIPE-under-pipefail class this diff fixes, regardless of payload size. ----
  IFS='|' read -r origin27 primary27 <<<"$(_setup_repo 27)"
  python3 -c "
print('#!/bin/sh')
print('echo \'' + ('x' * 200000) + '\' >&2')
print('echo \"remote: rejected because branch is behind policy\" >&2')
print('exit 1')
" > "$origin27/hooks/pre-receive"
  chmod +x "$origin27/hooks/pre-receive"
  git -C "$primary27" worktree add -q "$t/wt27" -b sm/hook-large-message main
  echo "feature-p27" >> "$t/wt27/file.txt"
  git -C "$t/wt27" commit -qam "feature p27"
  sha27="$(git -C "$t/wt27" rev-parse HEAD)"
  out27="$(_ms --repo "$primary27" --worktree "$t/wt27" --branch sm/hook-large-message --base main --checked-sha "$sha27" --wait-timeout 5 2>&1)"
  rc27=$?
  [ "$rc27" -eq 4 ] || { echo "FAIL: large hook rejection expected rc=4, got $rc27"; fails=1; }
  [ "$(_ledger_count sm/hook-large-message PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record for a large hook rejection message"; fails=1; }
  [ "$(_ledger_count sm/hook-large-message PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: a large hook rejection message was wrongly retried into PUSH_RACE_EXHAUSTED"; fails=1; }

  # ---- Test 28: (P1) an 'update' hook (not 'pre-receive') whose message contains a race keyword
  # ("behind") but NONE of hook_rejection_regex's literal keywords, and whose git-generated summary
  # says only "(hook declined)" -- NOT "(pre-receive hook declined)" -- must still be classified as
  # PUSH_FAILED via the "remote: "/"[remote rejected]" structural check alone, since no keyword
  # match exists anywhere. Verified empirically: a real local 'update' hook produces exactly this
  # wording on this git version. This is the one real case that isolates the "remote:" check as
  # the sole discriminator -- unlike Test 25/27, whose 'pre-receive' hooks are ALSO caught by
  # hook_rejection_regex's literal "pre-receive" keyword via git's own separate boilerplate. ----
  IFS='|' read -r origin28 primary28 <<<"$(_setup_repo 28)"
  cat > "$origin28/hooks/update" <<'HOOKEOF'
#!/bin/sh
echo "access denied: your changes are behind the required baseline" >&2
exit 1
HOOKEOF
  chmod +x "$origin28/hooks/update"
  git -C "$primary28" worktree add -q "$t/wt28" -b sm/update-hook-behind main
  echo "feature-p28" >> "$t/wt28/file.txt"
  git -C "$t/wt28" commit -qam "feature p28"
  sha28="$(git -C "$t/wt28" rev-parse HEAD)"
  out28="$(_ms --repo "$primary28" --worktree "$t/wt28" --branch sm/update-hook-behind --base main --checked-sha "$sha28" --wait-timeout 5 2>&1)"
  rc28=$?
  [ "$rc28" -eq 4 ] || { echo "FAIL: update-hook 'behind' collision expected rc=4, got $rc28: $out28"; fails=1; }
  echo "$out28" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message, got: $out28"; fails=1; }
  [ "$(_ledger_count sm/update-hook-behind PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record (update hook, no keyword match, must rely on 'remote:' framing)"; fails=1; }
  [ "$(_ledger_count sm/update-hook-behind PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: update-hook rejection with no keyword match was wrongly retried into PUSH_RACE_EXHAUSTED -- the exact gap the 'remote:' structural check exists to close"; fails=1; }

  # ---- Test 29: (P1) CRITICAL negative test -- a genuine concurrent server-side ref-lock race
  # ("cannot lock ref .../"incorrect old value provided") ALSO carries "remote: "/"[remote
  # rejected]" framing (verified empirically against two real concurrent pushes to a bare repo),
  # so it must NOT be swallowed by the hook check -- it must still be recovered as a race. Uses a
  # fake shim (deterministic; a real concurrent race is inherently flaky as a regression test) that
  # returns git's own EXACT real ref-lock-race wording on the first push, then delegates to the
  # real git (letting it genuinely succeed) on retry. ----
  IFS='|' read -r origin29 primary29 <<<"$(_setup_repo 29)"
  git -C "$primary29" worktree add -q "$t/wt29" -b sm/reflock-race main
  echo "feature-reflock" >> "$t/wt29/file.txt"
  git -C "$t/wt29" commit -qam "feature reflock"
  sha29="$(git -C "$t/wt29" rev-parse HEAD)"
  fake_git_dir29="$t/fake-git-29"
  mkdir -p "$fake_git_dir29"
  real_git_path29="$(command -v git)"
  counter29="$t/reflock-push-counter-29"
  : > "$counter29"
  cat > "$fake_git_dir29/git" <<GITSHIM
#!/usr/bin/env bash
real_git="$real_git_path29"
args=("\$@")
i=0
sub=""
while [ \$i -lt \${#args[@]} ]; do
  case "\${args[\$i]}" in
    -C) i=\$((i+2));;
    *) sub="\${args[\$i]}"; break;;
  esac
done
if [ "\$sub" = "push" ]; then
  n=\$(wc -l < "$counter29" | tr -d ' ')
  echo "attempt" >> "$counter29"
  if [ "\$n" = "0" ]; then
    echo "remote: error: cannot lock ref 'refs/heads/main': is at aaaa111 but expected bbbb222" >&2
    echo "! [remote rejected]  main -> main (incorrect old value provided)" >&2
    exit 1
  fi
fi
exec "\$real_git" "\$@"
GITSHIM
  chmod +x "$fake_git_dir29/git"
  out29="$(PATH="$fake_git_dir29:$PATH" _ms --repo "$primary29" --worktree "$t/wt29" --branch sm/reflock-race --base main --checked-sha "$sha29" --wait-timeout 5 2>&1)"
  rc29=$?
  [ "$rc29" -eq 0 ] || { echo "FAIL: ref-lock race expected rc=0 (recovered), got $rc29: $out29"; fails=1; }
  [ "$(_ledger_count sm/reflock-race PUSH_RACE_RECOVERED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_RACE_RECOVERED ledger record for a real ref-lock-race message"; fails=1; }
  [ "$(_ledger_count sm/reflock-race PUSH_FAILED)" = "0" ] || { echo "FAIL: ref-lock race was wrongly classified as PUSH_FAILED (hook check ran before the ref-lock-race check) -- the exact regression this test guards"; fails=1; }

  # ---- Test 30: (P2) --preflight-only with a STALE --checked-sha (branch has since moved to a
  # newer, different tip) must refuse (exit 7), never silently check the stale SHA and report
  # PREFLIGHT OK/CONFLICT about a commit that is no longer --branch's actual current state. ----
  IFS='|' read -r origin30 primary30 <<<"$(_setup_repo 30)"
  git -C "$primary30" worktree add -q "$t/wt30" -b sm/preflight-stale main
  echo "feature-stale-v1" >> "$t/wt30/file.txt"
  git -C "$t/wt30" commit -qam "feature stale v1"
  sha30_stale="$(git -C "$t/wt30" rev-parse HEAD)"
  # Branch moves forward AFTER the SHA above was "reviewed" -- --checked-sha is now stale.
  echo "feature-stale-v2" >> "$t/wt30/file.txt"
  git -C "$t/wt30" commit -qam "feature stale v2 (branch moved on)"
  out30="$(_ms --repo "$primary30" --worktree "$t/wt30" --branch sm/preflight-stale --base main --checked-sha "$sha30_stale" --preflight-only --wait-timeout 5 2>&1)"
  rc30=$?
  [ "$rc30" -eq 7 ] || { echo "FAIL: preflight with a stale --checked-sha (branch has since moved) expected rc=7, got $rc30: $out30"; fails=1; }
  echo "$out30" | grep -qi "does not match --checked-sha\|resolves to" || { echo "FAIL: expected a branch/checked-sha mismatch explanation, got: $out30"; fails=1; }

  # ---- Test 31: (P1) CRITICAL negative test -- a REAL, plausible hook message that happens to
  # contain the free-text phrase "cannot lock ref" as ordinary policy English (not git's own
  # ref-CAS parenthetical reason) must still be PUSH_FAILED, never treated as a ref-lock race. An
  # earlier revision of _is_ref_lock_race matched this phrase anywhere in the output and was fooled
  # by exactly this kind of message -- fixed by matching ONLY the "(incorrect old value provided)"
  # parenthetical, which git itself controls and a hook cannot produce. ----
  IFS='|' read -r origin31 primary31 <<<"$(_setup_repo 31)"
  cat > "$origin31/hooks/pre-receive" <<'HOOKEOF'
#!/bin/sh
echo "policy denied: cannot lock ref writes until CAB approval" >&2
exit 1
HOOKEOF
  chmod +x "$origin31/hooks/pre-receive"
  git -C "$primary31" worktree add -q "$t/wt31" -b sm/cab-policy-collision main
  echo "feature-p31" >> "$t/wt31/file.txt"
  git -C "$t/wt31" commit -qam "feature p31"
  sha31="$(git -C "$t/wt31" rev-parse HEAD)"
  out31="$(_ms --repo "$primary31" --worktree "$t/wt31" --branch sm/cab-policy-collision --base main --checked-sha "$sha31" --wait-timeout 5 2>&1)"
  rc31=$?
  [ "$rc31" -eq 4 ] || { echo "FAIL: CAB-policy 'cannot lock ref' collision expected rc=4, got $rc31: $out31"; fails=1; }
  echo "$out31" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message, got: $out31"; fails=1; }
  [ "$(_ledger_count sm/cab-policy-collision PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record (hook message coincidentally contained 'cannot lock ref')"; fails=1; }
  [ "$(_ledger_count sm/cab-policy-collision PUSH_RACE_RECOVERED)" = "0" ] || { echo "FAIL: CAB-policy hook message was wrongly classified as PUSH_RACE_RECOVERED"; fails=1; }
  [ "$(_ledger_count sm/cab-policy-collision PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: CAB-policy hook message was wrongly classified as PUSH_RACE_EXHAUSTED -- the exact free-text-collision bug this test guards"; fails=1; }

  # ---- Test 32: (P2) --preflight-only's merge-tree --write-tree call may increase the loose
  # object count (the dangling merge-tree result), but the lock dir, main ref, ledger, and repo
  # cleanliness stay exactly as Test 22 already asserts -- the READ-ONLY guarantee is scoped to
  # working tree/index/branch-refs/lock/ledger specifically, not "no git-internal footprint at
  # all" (see the reframed header comment). ----
  IFS='|' read -r origin32 primary32 <<<"$(_setup_repo 32)"
  git -C "$primary32" worktree add -q "$t/wt32" -b sm/preflight-object-write main
  echo "feature-objwrite" >> "$t/wt32/file.txt"
  git -C "$t/wt32" commit -qam "feature object write"
  sha32="$(git -C "$t/wt32" rev-parse HEAD)"
  # Genuine divergence on a DIFFERENT file, so the merge-tree result is a real, brand-new tree --
  # a merge-tree computed against an origin that never diverged just reuses the feature branch's
  # OWN already-existing tree object, writing nothing new (this is exactly why a naive version of
  # this test, without this divergent commit, saw no object-count change at all).
  echo "origin-side-objwrite" > "$primary32/other-file-32.txt"
  git -C "$primary32" add other-file-32.txt
  git -C "$primary32" commit -qam "origin-side change, different file"
  git -C "$primary32" push -q origin main
  objects_before32="$(git -C "$primary32" count-objects | cut -d' ' -f1)"
  out32="$(_ms --repo "$primary32" --worktree "$t/wt32" --branch sm/preflight-object-write --base main --checked-sha "$sha32" --preflight-only --wait-timeout 5 2>&1)"
  rc32=$?
  [ "$rc32" -eq 8 ] || { echo "FAIL: preflight object-write test expected rc=8, got $rc32: $out32"; fails=1; }
  objects_after32="$(git -C "$primary32" count-objects | cut -d' ' -f1)"
  [ "$objects_after32" -gt "$objects_before32" ] || { echo "FAIL: expected loose object count to increase (the documented merge-tree --write-tree exception) -- got before=$objects_before32 after=$objects_after32; if this now stays equal, the header comment's 2nd exception is stale and should be removed, not left describing behavior that no longer happens"; fails=1; }
  [ -z "$(git -C "$primary32" status --porcelain 2>/dev/null)" ] || { echo "FAIL: preflight left the working tree dirty despite the object-database exception being documented as write-only (no working-tree/index change)"; fails=1; }
  [ ! -e "$primary32/.git/MERGE_HEAD" ] || { echo "FAIL: preflight left MERGE_HEAD despite never running a real merge"; fails=1; }

  # ---- Test 33: (P2) confirms --preflight-only's fetch has fetch's OWN ordinary footprint
  # (.git/FETCH_HEAD written, new objects downloaded) -- documented explicitly after round 4 found
  # this undocumented, using the same independent-clone-advances-origin scenario as the checker's
  # own repro. This is expected, documented behavior, not a defect to chase further. ----
  IFS='|' read -r origin33 primary33 <<<"$(_setup_repo 33)"
  git -C "$primary33" worktree add -q "$t/wt33" -b sm/preflight-fetch-footprint main
  echo "feature-fetchfoot" >> "$t/wt33/file.txt"
  git -C "$t/wt33" commit -qam "feature fetch footprint"
  sha33="$(git -C "$t/wt33" rev-parse HEAD)"
  git clone -q "$primary33" "$t/other-clone33" >/dev/null 2>&1
  git -C "$t/other-clone33" remote set-url origin "$origin33"
  echo "independent-advance-33" > "$t/other-clone33/other-file-33.txt"
  git -C "$t/other-clone33" add other-file-33.txt
  git -C "$t/other-clone33" commit -qam "independent origin advance"
  git -C "$t/other-clone33" push -q origin main
  [ ! -e "$primary33/.git/FETCH_HEAD" ] || { echo "FAIL: test setup invariant broken -- FETCH_HEAD already present before preflight ran"; fails=1; }
  objects_before33="$(git -C "$primary33" count-objects | cut -d' ' -f1)"
  out33="$(_ms --repo "$primary33" --worktree "$t/wt33" --branch sm/preflight-fetch-footprint --base main --checked-sha "$sha33" --preflight-only --wait-timeout 5 2>&1)"
  rc33=$?
  [ "$rc33" -eq 8 ] || { echo "FAIL: preflight fetch-footprint test expected rc=8, got $rc33: $out33"; fails=1; }
  [ -e "$primary33/.git/FETCH_HEAD" ] || { echo "FAIL: expected .git/FETCH_HEAD to exist after preflight's fetch (documented, ordinary fetch footprint)"; fails=1; }
  objects_after33="$(git -C "$primary33" count-objects | cut -d' ' -f1)"
  [ "$objects_after33" -gt "$objects_before33" ] || { echo "FAIL: expected new objects to be downloaded from the independent origin advance"; fails=1; }
  [ -z "$(git -C "$primary33" status --porcelain 2>/dev/null)" ] || { echo "FAIL: preflight's fetch left the working tree dirty"; fails=1; }

  # ---- Test 34: (P1) CRITICAL negative test -- a hook that tries to LITERALLY SPOOF git's own
  # ref-lock-race parenthetical, including a fake full "! [remote rejected] ... (incorrect old
  # value provided)" line, must still be PUSH_FAILED. Verified empirically that git relays even a
  # spoofed line through the "remote: " prefix, and separately, correctly generates its OWN
  # unprefixed summary line with the TRUE reason -- _client_lines_only's job is to only ever look
  # at that second, unspoofable line. ----
  IFS='|' read -r origin34 primary34 <<<"$(_setup_repo 34)"
  cat > "$origin34/hooks/pre-receive" <<'HOOKEOF'
#!/bin/sh
echo "policy denied (incorrect old value provided)" >&2
echo " ! [remote rejected] main -> main (incorrect old value provided)" >&2
exit 1
HOOKEOF
  chmod +x "$origin34/hooks/pre-receive"
  git -C "$primary34" worktree add -q "$t/wt34" -b sm/hook-spoofs-reflock main
  echo "feature-p34" >> "$t/wt34/file.txt"
  git -C "$t/wt34" commit -qam "feature p34"
  sha34="$(git -C "$t/wt34" rev-parse HEAD)"
  out34="$(_ms --repo "$primary34" --worktree "$t/wt34" --branch sm/hook-spoofs-reflock --base main --checked-sha "$sha34" --wait-timeout 5 2>&1)"
  rc34=$?
  [ "$rc34" -eq 4 ] || { echo "FAIL: hook spoofing the ref-lock-race parenthetical expected rc=4, got $rc34: $out34"; fails=1; }
  echo "$out34" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message, got: $out34"; fails=1; }
  [ "$(_ledger_count sm/hook-spoofs-reflock PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record (hook tried to spoof the ref-lock-race parenthetical)"; fails=1; }
  [ "$(_ledger_count sm/hook-spoofs-reflock PUSH_RACE_RECOVERED)" = "0" ] || { echo "FAIL: spoofed ref-lock-race parenthetical was wrongly classified as PUSH_RACE_RECOVERED"; fails=1; }
  [ "$(_ledger_count sm/hook-spoofs-reflock PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: spoofed ref-lock-race parenthetical was wrongly classified as PUSH_RACE_EXHAUSTED -- the exact spoofing bug this test guards"; fails=1; }

  # ---- Test 35: (P1) CRITICAL negative test -- a genuine race on the initial push, followed by
  # an UNRELATED failure (auth/network, matching neither a race signature nor a recognized hook
  # rejection) on the FIRST retry, must stop immediately rather than burning a 3rd, pointless
  # attempt. An earlier revision only escalated on a confirmed hook rejection and silently
  # continued retrying on anything else it couldn't positively classify. ----
  IFS='|' read -r origin35 primary35 <<<"$(_setup_repo 35)"
  git -C "$primary35" worktree add -q "$t/wt35" -b sm/auth-fail-midrace main
  echo "feature-authfail" >> "$t/wt35/file.txt"
  git -C "$t/wt35" commit -qam "feature auth fail"
  sha35="$(git -C "$t/wt35" rev-parse HEAD)"
  fake_git_dir35="$t/fake-git-35"
  mkdir -p "$fake_git_dir35"
  real_git_path35="$(command -v git)"
  counter35="$t/push-counter-35"
  : > "$counter35"
  cat > "$fake_git_dir35/git" <<GITSHIM
#!/usr/bin/env bash
real_git="$real_git_path35"
args=("\$@")
i=0
sub=""
while [ \$i -lt \${#args[@]} ]; do
  case "\${args[\$i]}" in
    -C) i=\$((i+2));;
    *) sub="\${args[\$i]}"; break;;
  esac
done
if [ "\$sub" = "push" ]; then
  n=\$(wc -l < "$counter35" | tr -d ' ')
  echo "attempt" >> "$counter35"
  if [ "\$n" = "0" ]; then
    echo "! [rejected]  main -> main (fetch first)" >&2
    exit 1
  else
    echo "fatal: Authentication failed for '\''origin'\''" >&2
    exit 1
  fi
fi
exec "\$real_git" "\$@"
GITSHIM
  chmod +x "$fake_git_dir35/git"
  out35="$(PATH="$fake_git_dir35:$PATH" _ms --repo "$primary35" --worktree "$t/wt35" --branch sm/auth-fail-midrace --base main --checked-sha "$sha35" --wait-timeout 5 2>&1)"
  rc35=$?
  [ "$rc35" -eq 4 ] || { echo "FAIL: race-then-auth-failure expected rc=4, got $rc35: $out35"; fails=1; }
  attempt_count35="$(wc -l < "$counter35" | tr -d ' ')"
  [ "$attempt_count35" = "2" ] || { echo "FAIL: expected exactly 2 push attempts (initial race + 1 retry that hit the unrelated auth failure), got $attempt_count35 -- an unrelated failure must stop the loop immediately, not burn a pointless 3rd attempt"; fails=1; }
  [ "$(_ledger_count sm/auth-fail-midrace PUSH_RACE_RECOVERED)" = "0" ] || { echo "FAIL: race-then-auth-failure was wrongly classified as PUSH_RACE_RECOVERED"; fails=1; }

  # ---- Test 36: (P1) CRITICAL negative test -- while invocation A is mid-recovery (a real race
  # on its first push, then a slow recovery fetch), a SECOND, concurrent invocation B targeting the
  # SAME --repo must wait for A's lock, never merge/push into that same checkout while A's own
  # recovery is still in progress. An earlier revision released the lock at the top of each retry
  # attempt, letting B complete entirely mid-A's-recovery -- reproduced directly with two real
  # concurrent invocations before this fix (B finished successfully, rc=0, while A was still
  # recovering). The decisive assertion: once both finish, A's own final commit must be an ANCESTOR
  # of B's resulting main -- proof B's merge only happened after A's ENTIRE recovery (including
  # the lock's release) was done, not a race that could have landed B's commit onto a stale base. ----
  IFS='|' read -r origin36 primary36 <<<"$(_setup_repo 36)"
  git -C "$primary36" worktree add -q "$t/wt36a" -b sm/conc-race-a main
  echo "feature-36a" >> "$t/wt36a/file.txt"
  git -C "$t/wt36a" commit -qam "feature 36a"
  sha36a="$(git -C "$t/wt36a" rev-parse HEAD)"
  git -C "$primary36" worktree add -q "$t/wt36b" -b sm/conc-race-b main
  echo "feature-36b" > "$t/wt36b/other-file-36.txt"
  git -C "$t/wt36b" add other-file-36.txt
  git -C "$t/wt36b" commit -qam "feature 36b"
  sha36b="$(git -C "$t/wt36b" rev-parse HEAD)"
  fake_git_dir36="$t/fake-git-36"
  mkdir -p "$fake_git_dir36"
  real_git_path36="$(command -v git)"
  counter36="$t/push-counter-36"
  : > "$counter36"
  cat > "$fake_git_dir36/git" <<GITSHIM
#!/usr/bin/env bash
real_git="$real_git_path36"
args=("\$@")
i=0
sub=""
while [ \$i -lt \${#args[@]} ]; do
  case "\${args[\$i]}" in
    -C) i=\$((i+2));;
    *) sub="\${args[\$i]}"; break;;
  esac
done
if [ "\$sub" = "push" ]; then
  n=\$(wc -l < "$counter36" | tr -d ' ')
  echo "attempt" >> "$counter36"
  if [ "\$n" = "0" ]; then
    echo "! [rejected]  main -> main (fetch first)" >&2
    exit 1
  fi
elif [ "\$sub" = "fetch" ]; then
  sleep 3
fi
exec "\$real_git" "\$@"
GITSHIM
  chmod +x "$fake_git_dir36/git"
  (
    PATH="$fake_git_dir36:$PATH" SM_LOOP_STATE="$SM_LOOP_STATE" SM_MERGE_LEDGER="$SM_MERGE_LEDGER" bash "$MS" \
      --repo "$primary36" --worktree "$t/wt36a" --branch sm/conc-race-a --base main --checked-sha "$sha36a" \
      --wait-timeout 20 > "$t/out36a.log" 2>&1
    echo $? > "$t/rc36a"
  ) &
  pid36a=$!
  sleep 1.2  # let A get past its initial push failure and into the (slow) recovery fetch first
  # THE DECISIVE ASSERTION IS TIMING, NOT FINAL ANCESTRY: A's own recovery merge pulls in whatever
  # landed on origin in the meantime, so even a BROKEN (lock-released-too-early) run can still end
  # up with a plausible-looking, fully-linear final history -- A's recovery logic naturally
  # subsumes an interleaved change once it happens. What it can NEVER do is make B's own git
  # commands finish BEFORE A's lock is actually released, if the lock is genuinely held throughout.
  # Confirmed by direct reproduction: the pre-fix code has B complete in ~0s (races straight in);
  # the fixed code has B block for ~3s (A's full sleep) before proceeding.
  start36b=$(date +%s)
  SM_LOOP_STATE="$SM_LOOP_STATE" SM_MERGE_LEDGER="$SM_MERGE_LEDGER" bash "$MS" \
    --repo "$primary36" --worktree "$t/wt36b" --branch sm/conc-race-b --base main --checked-sha "$sha36b" \
    --wait-timeout 20 > "$t/out36b.log" 2>&1
  rc36b=$?
  end36b=$(date +%s)
  elapsed36b=$((end36b - start36b))
  wait "$pid36a"
  rc36a="$(cat "$t/rc36a")"
  [ "$rc36a" = 0 ] && [ "$rc36b" = 0 ] || { echo "FAIL: concurrent race-recovery test did not both succeed (rc_a=$rc36a rc_b=$rc36b)"; echo "out-a: $(cat "$t/out36a.log")"; echo "out-b: $(cat "$t/out36b.log")"; fails=1; }
  [ "$elapsed36b" -ge 2 ] || { echo "FAIL: B completed in ${elapsed36b}s -- expected B to be BLOCKED on A's lock for close to A's full 3s recovery sleep, not race straight in (serialization violated, the exact bug this test guards)"; fails=1; }
  [ -f "$primary36/file.txt" ] && grep -q "feature-36a" "$primary36/file.txt" || { echo "FAIL: concurrent race-recovery test lost A's change"; fails=1; }
  [ -f "$primary36/other-file-36.txt" ] && grep -q "feature-36b" "$primary36/other-file-36.txt" || { echo "FAIL: concurrent race-recovery test lost B's change"; fails=1; }

  # ---- Test 37: (P1) CRITICAL negative test -- a LOCAL 'pre-push' hook (client-side, runs BEFORE
  # git ever attempts the network-level push at all) whose message happens to say
  # "(incorrect old value provided)" verbatim must still be PUSH_FAILED, never a ref-lock race.
  # Unlike a server-side hook, pre-push's stderr has NO "remote: " relay prefix (or any other
  # marker) at all -- verified empirically -- so _client_lines_only's filter can't help here; the
  # fix is a filesystem-level check (_repo_has_pre_push_hook), not another text pattern. ----
  IFS='|' read -r origin37 primary37 <<<"$(_setup_repo 37)"
  cat > "$primary37/.git/hooks/pre-push" <<'HOOKEOF'
#!/bin/sh
echo "(incorrect old value provided)" >&2
exit 1
HOOKEOF
  chmod +x "$primary37/.git/hooks/pre-push"
  git -C "$primary37" worktree add -q "$t/wt37" -b sm/local-prepush-reflock main
  echo "feature-p37" >> "$t/wt37/file.txt"
  git -C "$t/wt37" commit -qam "feature p37"
  sha37="$(git -C "$t/wt37" rev-parse HEAD)"
  out37="$(_ms --repo "$primary37" --worktree "$t/wt37" --branch sm/local-prepush-reflock --base main --checked-sha "$sha37" --wait-timeout 5 2>&1)"
  rc37=$?
  [ "$rc37" -eq 4 ] || { echo "FAIL: local pre-push hook spoofing the ref-lock-race parenthetical expected rc=4, got $rc37: $out37"; fails=1; }
  echo "$out37" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message, got: $out37"; fails=1; }
  [ "$(_ledger_count sm/local-prepush-reflock PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record (local pre-push hook, no server contact at all)"; fails=1; }
  [ "$(_ledger_count sm/local-prepush-reflock PUSH_RACE_RECOVERED)" = "0" ] || { echo "FAIL: local pre-push hook rejection was wrongly classified as PUSH_RACE_RECOVERED"; fails=1; }
  [ "$(_ledger_count sm/local-prepush-reflock PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: local pre-push hook rejection was wrongly classified as PUSH_RACE_EXHAUSTED -- the exact local-hook spoofing bug this test guards"; fails=1; }

  # ---- Test 38: (P1) CRITICAL negative test -- the SAME local 'pre-push' hook gap, but for the
  # PLAIN keyword race check (_is_race), not the ref-lock parenthetical -- a hook message
  # containing an ordinary race-shaped word ("behind") with none of _is_hook_rejection's own
  # keywords, and no "remote: " framing, must also stay PUSH_FAILED. This is a distinct sibling
  # bug from Test 37 (different classifier function), independently confirmed real before fixing:
  # a bare "_repo_has_pre_push_hook" guard on _is_ref_lock_race alone did NOT close this one. ----
  IFS='|' read -r origin38 primary38 <<<"$(_setup_repo 38)"
  cat > "$primary38/.git/hooks/pre-push" <<'HOOKEOF'
#!/bin/sh
echo "your branch appears behind our compliance baseline, contact IT" >&2
exit 1
HOOKEOF
  chmod +x "$primary38/.git/hooks/pre-push"
  git -C "$primary38" worktree add -q "$t/wt38" -b sm/local-prepush-keyword main
  echo "feature-p38" >> "$t/wt38/file.txt"
  git -C "$t/wt38" commit -qam "feature p38"
  sha38="$(git -C "$t/wt38" rev-parse HEAD)"
  out38="$(_ms --repo "$primary38" --worktree "$t/wt38" --branch sm/local-prepush-keyword --base main --checked-sha "$sha38" --wait-timeout 5 2>&1)"
  rc38=$?
  [ "$rc38" -eq 4 ] || { echo "FAIL: local pre-push hook keyword collision expected rc=4, got $rc38: $out38"; fails=1; }
  echo "$out38" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message, got: $out38"; fails=1; }
  [ "$(_ledger_count sm/local-prepush-keyword PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record (local pre-push hook, plain-keyword collision)"; fails=1; }
  [ "$(_ledger_count sm/local-prepush-keyword PUSH_RACE_RECOVERED)" = "0" ] || { echo "FAIL: local pre-push hook keyword collision was wrongly classified as PUSH_RACE_RECOVERED"; fails=1; }
  [ "$(_ledger_count sm/local-prepush-keyword PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: local pre-push hook keyword collision was wrongly classified as PUSH_RACE_EXHAUSTED -- the exact sibling spoofing bug this test guards"; fails=1; }

  # ---- Test 39: (P1) CRITICAL negative test -- a TOCTOU variant of Test 37/38: a pre-push hook
  # that deletes ITSELF (rm -f "$0") as its own last action right before exiting nonzero must still
  # be PUSH_FAILED, never a race -- proving the hook-presence check is sampled ONCE, BEFORE the
  # first push attempt, not re-checked afterward (by which point the hook is provably gone from
  # disk). An earlier revision called _repo_has_pre_push_hook fresh inside each classifier, AFTER
  # the push had already failed -- exactly the window this hook exploits. ----
  IFS='|' read -r origin39 primary39 <<<"$(_setup_repo 39)"
  cat > "$primary39/.git/hooks/pre-push" <<'HOOKEOF'
#!/bin/sh
echo "(incorrect old value provided)" >&2
rm -f "$0"
exit 1
HOOKEOF
  chmod +x "$primary39/.git/hooks/pre-push"
  git -C "$primary39" worktree add -q "$t/wt39" -b sm/self-removing-hook main
  echo "feature-p39" >> "$t/wt39/file.txt"
  git -C "$t/wt39" commit -qam "feature p39"
  sha39="$(git -C "$t/wt39" rev-parse HEAD)"
  out39="$(_ms --repo "$primary39" --worktree "$t/wt39" --branch sm/self-removing-hook --base main --checked-sha "$sha39" --wait-timeout 5 2>&1)"
  rc39=$?
  [ ! -e "$primary39/.git/hooks/pre-push" ] || { echo "FAIL: test setup invariant broken -- the hook should have deleted itself"; fails=1; }
  [ "$rc39" -eq 4 ] || { echo "FAIL: self-removing pre-push hook expected rc=4, got $rc39: $out39"; fails=1; }
  echo "$out39" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message, got: $out39"; fails=1; }
  [ "$(_ledger_count sm/self-removing-hook PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record (self-removing pre-push hook)"; fails=1; }
  [ "$(_ledger_count sm/self-removing-hook PUSH_RACE_RECOVERED)" = "0" ] || { echo "FAIL: self-removing pre-push hook was wrongly classified as PUSH_RACE_RECOVERED -- the exact TOCTOU bug this test guards"; fails=1; }
  [ "$(_ledger_count sm/self-removing-hook PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: self-removing pre-push hook was wrongly classified as PUSH_RACE_EXHAUSTED"; fails=1; }

  # ---- Test 40: (P1) CRITICAL negative test -- ANOTHER TOCTOU variant: no pre-push hook exists
  # when the initial sample runs (attempt 1 races normally), but one is INSTALLED during the
  # recovery fetch, before attempt 2's own push, then deletes itself. Must still stop at exactly 2
  # push attempts with PUSH_RACE_EXHAUSTED/PUSH_FAILED-equivalent, never a 3rd, unauthorized push
  # after the hook's rejection. Proves the monotonic re-sample (OR'd before every retry, never
  # reset) catches a hook that only appears MID-recovery, not just one present from the start. ----
  IFS='|' read -r origin40 primary40 <<<"$(_setup_repo 40)"
  git -C "$primary40" worktree add -q "$t/wt40" -b sm/mid-recovery-hook main
  echo "feature-p40" >> "$t/wt40/file.txt"
  git -C "$t/wt40" commit -qam "feature p40"
  sha40="$(git -C "$t/wt40" rev-parse HEAD)"
  fake_git_dir40="$t/fake-git-40"
  mkdir -p "$fake_git_dir40"
  real_git_path40="$(command -v git)"
  counter40="$t/push-counter-40"
  : > "$counter40"
  hook_path40="$primary40/.git/hooks/pre-push"
  cat > "$fake_git_dir40/git" <<GITSHIM
#!/usr/bin/env bash
real_git="$real_git_path40"
args=("\$@")
i=0
sub=""
while [ \$i -lt \${#args[@]} ]; do
  case "\${args[\$i]}" in
    -C) i=\$((i+2));;
    *) sub="\${args[\$i]}"; break;;
  esac
done
if [ "\$sub" = "push" ]; then
  n=\$(wc -l < "$counter40" | tr -d ' ')
  echo "attempt" >> "$counter40"
  if [ "\$n" = "0" ]; then
    echo "! [rejected]  main -> main (fetch first)" >&2
    exit 1
  fi
elif [ "\$sub" = "fetch" ]; then
  n=\$(wc -l < "$counter40" | tr -d ' ')
  if [ "\$n" = "1" ] && [ ! -e "$hook_path40" ]; then
    printf '#!/bin/sh\necho "(incorrect old value provided)" >&2\nrm -f "\$0"\nexit 1\n' > "$hook_path40"
    chmod +x "$hook_path40"
  fi
fi
exec "\$real_git" "\$@"
GITSHIM
  chmod +x "$fake_git_dir40/git"
  out40="$(PATH="$fake_git_dir40:$PATH" _ms --repo "$primary40" --worktree "$t/wt40" --branch sm/mid-recovery-hook --base main --checked-sha "$sha40" --wait-timeout 5 2>&1)"
  rc40=$?
  [ "$rc40" -eq 4 ] || { echo "FAIL: hook installed mid-recovery expected rc=4, got $rc40: $out40"; fails=1; }
  attempt_count40="$(wc -l < "$counter40" | tr -d ' ')"
  [ "$attempt_count40" = "2" ] || { echo "FAIL: expected exactly 2 push attempts (a hook installed mid-recovery must stop the loop, not burn an unauthorized 3rd push), got $attempt_count40"; fails=1; }
  [ "$(_ledger_count sm/mid-recovery-hook PUSH_RACE_RECOVERED)" = "0" ] || { echo "FAIL: hook installed mid-recovery was wrongly classified as PUSH_RACE_RECOVERED -- the exact TOCTOU bug this test guards"; fails=1; }

  # ---- Test 41: (P2) --preflight-only's own 'git fetch origin' failing (network/permissions)
  # must exit 7, read-only, no side effects -- an existing, correct code path with zero prior
  # selfcheck coverage. ----
  IFS='|' read -r origin41 primary41 <<<"$(_setup_repo 41)"
  git -C "$primary41" worktree add -q "$t/wt41" -b sm/preflight-fetch-fail main
  echo "feature-p41" >> "$t/wt41/file.txt"
  git -C "$t/wt41" commit -qam "feature p41"
  sha41="$(git -C "$t/wt41" rev-parse HEAD)"
  git -C "$primary41" remote set-url origin "$t/nonexistent-origin-41"
  main_before41="$(git -C "$primary41" rev-parse main)"
  out41="$(_ms --repo "$primary41" --worktree "$t/wt41" --branch sm/preflight-fetch-fail --base main --checked-sha "$sha41" --preflight-only --wait-timeout 5 2>&1)"
  rc41=$?
  [ "$rc41" -eq 7 ] || { echo "FAIL: preflight fetch failure expected rc=7, got $rc41: $out41"; fails=1; }
  echo "$out41" | grep -qi "failed to fetch" || { echo "FAIL: expected a 'failed to fetch' message, got: $out41"; fails=1; }
  main_after41="$(git -C "$primary41" rev-parse main)"
  [ "$main_after41" = "$main_before41" ] || { echo "FAIL: preflight fetch failure advanced main when it should be read-only"; fails=1; }
  [ -z "$(git -C "$primary41" status --porcelain 2>/dev/null)" ] || { echo "FAIL: preflight fetch failure left the working tree dirty"; fails=1; }
  [ ! -d "$primary41/.secondmate/merge-sequencer.lock" ] || { echo "FAIL: preflight fetch failure created a lock directory"; fails=1; }

  # ---- Test 42: (P1) the recovery loop's OWN 'git fetch origin' call (inside the retry loop,
  # before the recovery merge) failing must exit 4 with PUSH_RACE_EXHAUSTED, retaining the local
  # merge commit -- an existing, correct code path with zero prior selfcheck coverage. ----
  IFS='|' read -r origin42 primary42 <<<"$(_setup_repo 42)"
  git -C "$primary42" worktree add -q "$t/wt42" -b sm/recovery-fetch-fail main
  echo "feature-p42" >> "$t/wt42/file.txt"
  git -C "$t/wt42" commit -qam "feature p42"
  sha42="$(git -C "$t/wt42" rev-parse HEAD)"
  main_before42="$(git -C "$primary42" rev-parse main)"
  fake_git_dir42="$t/fake-git-42"
  mkdir -p "$fake_git_dir42"
  real_git_path42="$(command -v git)"
  cat > "$fake_git_dir42/git" <<GITSHIM
#!/usr/bin/env bash
real_git="$real_git_path42"
args=("\$@")
i=0
sub=""
while [ \$i -lt \${#args[@]} ]; do
  case "\${args[\$i]}" in
    -C) i=\$((i+2));;
    *) sub="\${args[\$i]}"; break;;
  esac
done
if [ "\$sub" = "push" ]; then
  echo "! [rejected]  main -> main (fetch first)" >&2
  exit 1
elif [ "\$sub" = "fetch" ]; then
  echo "fatal: unable to access origin: simulated network failure" >&2
  exit 1
fi
exec "\$real_git" "\$@"
GITSHIM
  chmod +x "$fake_git_dir42/git"
  out42="$(PATH="$fake_git_dir42:$PATH" _ms --repo "$primary42" --worktree "$t/wt42" --branch sm/recovery-fetch-fail --base main --checked-sha "$sha42" --wait-timeout 5 2>&1)"
  rc42=$?
  [ "$rc42" -eq 4 ] || { echo "FAIL: recovery fetch failure expected rc=4, got $rc42: $out42"; fails=1; }
  echo "$out42" | grep -qi "failed to fetch origin before attempt" || { echo "FAIL: expected a 'failed to fetch origin before attempt' message, got: $out42"; fails=1; }
  main_after42="$(git -C "$primary42" rev-parse main)"
  [ "$main_after42" != "$main_before42" ] || { echo "FAIL: local merge commit was not retained despite the recovery fetch failing"; fails=1; }
  [ "$(_ledger_count sm/recovery-fetch-fail PUSH_RACE_EXHAUSTED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_RACE_EXHAUSTED ledger record for a recovery fetch failure"; fails=1; }

  # ---- Test 43: (P2) '--preflight-only --message ""' and '--preflight-only --test ""' must
  # still refuse (exit 2) -- an earlier revision checked "[ -n "$test_cmd" ]", which treats an
  # EXPLICITLY-passed empty value the same as the flag never being given at all, silently letting
  # a generic wrapper that always forwards "--message \"${MESSAGE:-}\"" bypass the documented
  # "cannot be combined with --test or --message" contract. ----
  IFS='|' read -r origin43 primary43 <<<"$(_setup_repo 43)"
  git -C "$primary43" worktree add -q "$t/wt43" -b sm/preflight-empty-flag main
  echo "feature-p43" >> "$t/wt43/file.txt"
  git -C "$t/wt43" commit -qam "feature p43"
  sha43="$(git -C "$t/wt43" rev-parse HEAD)"
  out43a="$(_ms --repo "$primary43" --worktree "$t/wt43" --branch sm/preflight-empty-flag --base main --checked-sha "$sha43" --preflight-only --message "" --wait-timeout 5 2>&1)"
  rc43a=$?
  [ "$rc43a" -eq 2 ] || { echo "FAIL: --preflight-only --message '' expected rc=2, got $rc43a: $out43a"; fails=1; }
  out43b="$(_ms --repo "$primary43" --worktree "$t/wt43" --branch sm/preflight-empty-flag --base main --checked-sha "$sha43" --preflight-only --test "" --wait-timeout 5 2>&1)"
  rc43b=$?
  [ "$rc43b" -eq 2 ] || { echo "FAIL: --preflight-only --test '' expected rc=2, got $rc43b: $out43b"; fails=1; }

  # ---- Test 44: (P1) CRITICAL negative test -- fabricated LOCAL text (not from any hook, not
  # from git itself -- simulating a transport helper/proxy/credential-helper writing to stderr)
  # containing a bare race keyword ("behind") but NOT git's own "[rejected]" structural summary
  # line must still be PUSH_FAILED, never a race. _is_race's bare keyword match was vulnerable to
  # ANY source of local stderr text, not just pre-push hooks (which at least have an installable
  # file _repo_has_pre_push_hook can check for) -- this has no such file at all. Fixed the same
  # structural way _is_ref_lock_race already was: require git's own "[rejected]" (bare, non-
  # "[remote rejected]") marker alongside the keyword, since arbitrary external text has no reason
  # to replicate that exact structural line. ----
  IFS='|' read -r origin44 primary44 <<<"$(_setup_repo 44)"
  git -C "$primary44" worktree add -q "$t/wt44" -b sm/fabricated-transport-text main
  echo "feature-p44" >> "$t/wt44/file.txt"
  git -C "$t/wt44" commit -qam "feature p44"
  sha44="$(git -C "$t/wt44" rev-parse HEAD)"
  fake_git_dir44="$t/fake-git-44"
  mkdir -p "$fake_git_dir44"
  real_git_path44="$(command -v git)"
  cat > "$fake_git_dir44/git" <<GITSHIM
#!/usr/bin/env bash
real_git="$real_git_path44"
args=("\$@")
i=0
sub=""
while [ \$i -lt \${#args[@]} ]; do
  case "\${args[\$i]}" in
    -C) i=\$((i+2));;
    *) sub="\${args[\$i]}"; break;;
  esac
done
if [ "\$sub" = "push" ]; then
  echo "fatal: transport backend is behind on maintenance" >&2
  exit 1
fi
exec "\$real_git" "\$@"
GITSHIM
  chmod +x "$fake_git_dir44/git"
  out44="$(PATH="$fake_git_dir44:$PATH" _ms --repo "$primary44" --worktree "$t/wt44" --branch sm/fabricated-transport-text --base main --checked-sha "$sha44" --wait-timeout 5 2>&1)"
  rc44=$?
  [ "$rc44" -eq 4 ] || { echo "FAIL: fabricated transport-text collision expected rc=4, got $rc44: $out44"; fails=1; }
  echo "$out44" | grep -qi "PUSH FAILED" || { echo "FAIL: expected a PUSH FAILED message, got: $out44"; fails=1; }
  [ "$(_ledger_count sm/fabricated-transport-text PUSH_FAILED)" = "1" ] || { echo "FAIL: expected exactly one PUSH_FAILED ledger record (fabricated non-git transport text, no '[rejected]' structural marker)"; fails=1; }
  [ "$(_ledger_count sm/fabricated-transport-text PUSH_RACE_EXHAUSTED)" = "0" ] || { echo "FAIL: fabricated transport text was wrongly classified as PUSH_RACE_EXHAUSTED -- the exact bug this test guards"; fails=1; }

  # ======================= ledger-only dirt (bin/ledger-lock.py) -- Tests 45+ =======================
  # _ll_setup <n> <branch>: repo n whose primary TRACKS audit/metrics.jsonl + decisions.jsonl (one JSON line
  # each, committed + pushed), a linked worktree on <branch> with one feature commit. Sets ll_primary/ll_wt/ll_sha.
  _ll_setup() {
    local n="$1" br="$2" po
    IFS='|' read -r po ll_primary <<<"$(_setup_repo "$n")"
    mkdir -p "$ll_primary/audit"
    echo '{"n":0}' > "$ll_primary/audit/metrics.jsonl"; echo '{"d":0}' > "$ll_primary/decisions.jsonl"
    git -C "$ll_primary" add audit/metrics.jsonl decisions.jsonl
    if [ "${3:-}" = "mledger" ]; then   # also TRACK a one-line merge ledger (default layout path)
      echo '{"branch":"sm/earlier","reason_code":"SUCCESS"}' > "$ll_primary/audit/merge-ledger.jsonl"
      git -C "$ll_primary" add audit/merge-ledger.jsonl
    fi
    git -C "$ll_primary" commit -q -m ledgers
    git -C "$ll_primary" push -q origin main
    ll_wt="$t/wt$n"
    git -C "$ll_primary" worktree add -q "$ll_wt" -b "$br" main
    echo "feature-$n" >> "$ll_wt/file.txt"
    git -C "$ll_wt" commit -qam "feature $n"
    ll_sha="$(git -C "$ll_wt" rev-parse HEAD)"
  }
  _ll_nonlock_status() { git -C "$1" status --porcelain | grep -v '\.lock$' || true; }
  _ll_audit_commits() { git -C "$1" log --format=%s | grep -c '^audit: ledgers right before' || true; }
  _ll_lines() { wc -l < "$1" | tr -d ' '; }

  # ---- Test 45 (a): ledger-only dirt before start -> ONE audit commit, exact subject, exactly those paths ----
  _ll_setup 45 sm/ledger-a
  p45="$ll_primary"; sha45="$ll_sha"
  echo '{"n":1}' >> "$p45/audit/metrics.jsonl"; echo '{"d":1}' >> "$p45/decisions.jsonl"
  mkdir -p "$p45/audit/flow"; echo "flow body" > "$p45/audit/flow/x.md"
  out45="$(_ms --repo "$p45" --worktree "$ll_wt" --branch sm/ledger-a --base main --checked-sha "$sha45" --wait-timeout 5 2>&1)"; rc45=$?
  [ "$rc45" -eq 0 ] || { echo "FAIL: (a) ledger-only dirt expected rc=0, got $rc45: $out45"; fails=1; }
  [ "$(_ll_audit_commits "$p45")" = "1" ] || { echo "FAIL: (a) expected exactly one audit commit"; fails=1; }
  [ "$(git -C "$p45" log -1 --format=%s HEAD^)" = "audit: ledgers right before ledger-a merge" ] || { echo "FAIL: (a) wrong audit commit subject: $(git -C "$p45" log -1 --format=%s HEAD^)"; fails=1; }
  [ "$(git -C "$p45" show --name-only --format= HEAD^ | sort | tr '\n' ' ')" = "audit/flow/x.md audit/metrics.jsonl decisions.jsonl " ] || { echo "FAIL: (a) audit commit must contain exactly the dirty ledger paths: $(git -C "$p45" show --name-only --format= HEAD^ | tr '\n' ' ')"; fails=1; }
  [ "$(_ll_lines "$p45/audit/metrics.jsonl")" = "2" ] && [ "$(_ll_lines "$p45/decisions.jsonl")" = "2" ] || { echo "FAIL: (a) ledger lines lost"; fails=1; }
  [ -z "$(_ll_nonlock_status "$p45")" ] || { echo "FAIL: (a) primary not clean after merge: $(_ll_nonlock_status "$p45")"; fails=1; }
  [ "$(git -C "$p45" show HEAD:audit/metrics.jsonl | wc -l | tr -d ' ')" = "2" ] || { echo "FAIL: (a) HEAD lacks the committed ledger line"; fails=1; }

  # ---- Test 46 (b): a second invocation for the same task -> "(retry 1)" ----
  echo "feature-46" >> "$ll_wt/file.txt"; git -C "$ll_wt" commit -qam "feature 46"
  sha46="$(git -C "$ll_wt" rev-parse HEAD)"
  echo '{"n":2}' >> "$p45/audit/metrics.jsonl"
  out46="$(_ms --repo "$p45" --worktree "$ll_wt" --branch sm/ledger-a --base main --checked-sha "$sha46" --wait-timeout 5 2>&1)"; rc46=$?
  [ "$rc46" -eq 0 ] || { echo "FAIL: (b) second invocation expected rc=0, got $rc46: $out46"; fails=1; }
  [ "$(git -C "$p45" log -1 --format=%s HEAD^)" = "audit: ledgers right before ledger-a merge (retry 1)" ] || { echo "FAIL: (b) expected '(retry 1)', got: $(git -C "$p45" log -1 --format=%s HEAD^)"; fails=1; }

  # ---- Test 47 (c): NEW ledger dirt appearing DURING the gate (--test appends to the PRIMARY) -> tolerated,
  # merge succeeds, the line is NOT in the merge commit but is still there, uncommitted ----
  _ll_setup 47 sm/ledger-c
  p47="$ll_primary"
  out47="$(_ms --repo "$p47" --worktree "$ll_wt" --branch sm/ledger-c --base main --checked-sha "$ll_sha" --wait-timeout 5 --test "echo '{\"n\":9}' >> '$p47/audit/metrics.jsonl'" 2>&1)"; rc47=$?
  [ "$rc47" -eq 0 ] || { echo "FAIL: (c) ledger dirt during the gate expected rc=0, got $rc47: $out47"; fails=1; }
  echo "$out47" | grep -q "NOTE: ledger-only changes" || { echo "FAIL: (c) expected the tolerated-dirt NOTE: $out47"; fails=1; }
  git -C "$p47" show HEAD:audit/metrics.jsonl | grep -q '"n":9' && { echo "FAIL: (c) merge commit must NOT contain the during-gate ledger line"; fails=1; }
  grep -q '"n":9' "$p47/audit/metrics.jsonl" || { echo "FAIL: (c) during-gate ledger line was lost"; fails=1; }
  [ "$(_ll_nonlock_status "$p47")" = " M audit/metrics.jsonl" ] || { echo "FAIL: (c) the line must stay as uncommitted dirt: $(_ll_nonlock_status "$p47")"; fails=1; }
  [ "$(_ll_audit_commits "$p47")" = "0" ] || { echo "FAIL: (c) nothing may be committed during/after the gate"; fails=1; }
  [ "$(git -C "$p47" rev-parse main)" = "$(git --git-dir="$t/origin-47" rev-parse main)" ] || { echo "FAIL: (c) push did not complete"; fails=1; }

  # ---- Test 48 (d): NON-ledger dirt + ledger dirt -> rc 2, old message, nothing committed, ledger untouched ----
  _ll_setup 48 sm/ledger-d
  p48="$ll_primary"
  echo "stray" >> "$p48/file.txt"; echo '{"n":1}' >> "$p48/audit/metrics.jsonl"
  head48="$(git -C "$p48" rev-parse HEAD)"; sum48="$(cksum < "$p48/audit/metrics.jsonl")"
  out48="$(_ms --repo "$p48" --worktree "$ll_wt" --branch sm/ledger-d --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rc48=$?
  [ "$rc48" -eq 2 ] || { echo "FAIL: (d) mixed dirt expected rc=2, got $rc48: $out48"; fails=1; }
  echo "$out48" | grep -q "is not in a clean, mergeable state (uncommitted changes present that this invocation did not create)" || { echo "FAIL: (d) expected the old refusal message: $out48"; fails=1; }
  [ "$(git -C "$p48" rev-parse HEAD)" = "$head48" ] && [ "$(cksum < "$p48/audit/metrics.jsonl")" = "$sum48" ] || { echo "FAIL: (d) refusal must not commit or touch anything"; fails=1; }
  [ -z "$(git -C "$p48" diff --cached --name-only)" ] || { echo "FAIL: (d) refusal must not stage anything"; fails=1; }

  # ---- Test 49 (e): NON-ledger dirt appearing DURING the gate -> rc 2 ----
  _ll_setup 49 sm/ledger-e
  p49="$ll_primary"
  out49="$(_ms --repo "$p49" --worktree "$ll_wt" --branch sm/ledger-e --base main --checked-sha "$ll_sha" --wait-timeout 5 --test "echo stray >> '$p49/file.txt'" 2>&1)"; rc49=$?
  [ "$rc49" -eq 2 ] || { echo "FAIL: (e) non-ledger dirt during the gate expected rc=2, got $rc49: $out49"; fails=1; }

  # ---- Test 50 (f): SM_STRICT_CLEAN=1 with ledger-only dirt -> OLD behaviour: rc 2, no audit commit ----
  _ll_setup 50 sm/ledger-f
  p50="$ll_primary"; echo '{"n":1}' >> "$p50/audit/metrics.jsonl"
  head50="$(git -C "$p50" rev-parse HEAD)"
  out50="$(SM_STRICT_CLEAN=1 _ms --repo "$p50" --worktree "$ll_wt" --branch sm/ledger-f --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rc50=$?
  [ "$rc50" -eq 2 ] || { echo "FAIL: (f) strict mode expected rc=2, got $rc50: $out50"; fails=1; }
  echo "$out50" | grep -q "is not in a clean, mergeable state" || { echo "FAIL: (f) strict mode must keep the old message: $out50"; fails=1; }
  [ "$(git -C "$p50" rev-parse HEAD)" = "$head50" ] && [ "$(_ll_audit_commits "$p50")" = "0" ] || { echo "FAIL: (f) strict mode must not commit"; fails=1; }

  # ---- Test 51 (g): tampering -> rc 2, repo untouched (edited history / symlinked ledger / deleted ledger) ----
  for tamper in rewrite symlink delete; do
    _ll_setup "51$tamper" "sm/ledger-g-$tamper"
    pg="$ll_primary"
    case "$tamper" in
      rewrite) echo '{"n":777}' > "$pg/audit/metrics.jsonl" ;;
      symlink) rm "$pg/decisions.jsonl"; ln -s file.txt "$pg/decisions.jsonl" ;;
      delete) rm "$pg/audit/metrics.jsonl" ;;
    esac
    headg="$(git -C "$pg" rev-parse HEAD)"; stg="$(git -C "$pg" status --porcelain)"
    outg="$(_ms --repo "$pg" --worktree "$ll_wt" --branch "sm/ledger-g-$tamper" --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rcg=$?
    [ "$rcg" -eq 2 ] || { echo "FAIL: (g/$tamper) tampered ledger expected rc=2, got $rcg: $outg"; fails=1; }
    [ "$(git -C "$pg" rev-parse HEAD)" = "$headg" ] && [ "$(git -C "$pg" status --porcelain)" = "$stg" ] || { echo "FAIL: (g/$tamper) repo must be untouched"; fails=1; }
    [ "$(git -C "$pg" diff --cached --name-only)" = "" ] || { echo "FAIL: (g/$tamper) nothing may be staged"; fails=1; }
    case "$tamper" in
      rewrite) grep -q '777' "$pg/audit/metrics.jsonl" || { echo "FAIL: (g/rewrite) tampered content must be left as found"; fails=1; } ;;
      symlink) [ -L "$pg/decisions.jsonl" ] || { echo "FAIL: (g/symlink) symlink must be left as found"; fails=1; } ;;
      delete) [ ! -e "$pg/audit/metrics.jsonl" ] || { echo "FAIL: (g/delete) deletion must not be undone"; fails=1; } ;;
    esac
  done

  # ---- Test 52 (h): concurrent ledger writers while a merge runs -> merge succeeds or refuses cleanly and
  # HEAD + working copy together contain every appended line exactly once ----
  _ll_setup 52 sm/ledger-h
  p52="$ll_primary"; echo '{"n":1}' >> "$p52/audit/metrics.jsonl"
  (
    i=0
    while [ "$i" -lt 60 ]; do
      i=$((i+1)); echo "{\"w\":$i}" | python3 "$SCRIPT_DIR/ledger-lock.py" append --path "$p52/audit/metrics.jsonl"
    done
  ) &
  writer52=$!
  out52="$(_ms --repo "$p52" --worktree "$ll_wt" --branch sm/ledger-h --base main --checked-sha "$ll_sha" --wait-timeout 5 --test "sleep 1" 2>&1)"; rc52=$?
  wait "$writer52"
  { [ "$rc52" -eq 0 ] || [ "$rc52" -eq 2 ]; } || { echo "FAIL: (h) concurrent writers: merge must succeed or refuse cleanly, got rc=$rc52: $out52"; fails=1; }
  python3 - "$p52" <<'PYEOF52' || { echo "FAIL: (h) a concurrently appended line was lost, duplicated or torn"; fails=1; }
import json, subprocess, sys
repo = sys.argv[1]
work = open(repo + "/audit/metrics.jsonl", "rb").read()
head = subprocess.run(["git", "-C", repo, "show", "HEAD:audit/metrics.jsonl"], capture_output=True).stdout
assert work.startswith(head) and work.endswith(b"\n"), "HEAD blob must be a whole-line prefix of the working file"
recs = [json.loads(x) for x in work.decode().split("\n")[:-1]]
keys = sorted(json.dumps(r, sort_keys=True) for r in recs)
want = sorted(json.dumps(r, sort_keys=True) for r in [{"n": 0}, {"n": 1}] + [{"w": i} for i in range(1, 61)])
assert keys == want, (len(keys), len(want))
PYEOF52

  # ---- Test 53 (i): a gate refusal with ledger dirt: the audit commit is made, rc stays 1 (documented) ----
  _ll_setup 53 sm/ledger-i
  p53="$ll_primary"; echo '{"n":1}' >> "$p53/audit/metrics.jsonl"
  echo uncommitted >> "$ll_wt/file.txt"   # dirty worktree -> verify-gate.sh refuses
  out53="$(_ms --repo "$p53" --worktree "$ll_wt" --branch sm/ledger-i --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rc53=$?
  [ "$rc53" -eq 1 ] || { echo "FAIL: (i) gate refusal expected rc=1, got $rc53: $out53"; fails=1; }
  [ "$(git -C "$p53" log -1 --format=%s)" = "audit: ledgers right before ledger-i merge" ] || { echo "FAIL: (i) audit commit expected even on gate refusal"; fails=1; }

  # ---- Test 54: a branch that itself touches a ledger file that went dirty DURING the gate -> git refuses
  # the merge -> MERGE_REJECTED (rc 3), repo unchanged, the dirty line intact ----
  _ll_setup 54 sm/ledger-edge
  p54="$ll_primary"
  echo '{"n":"branch"}' >> "$ll_wt/audit/metrics.jsonl"; git -C "$ll_wt" commit -qam "branch edits the ledger"
  sha54="$(git -C "$ll_wt" rev-parse HEAD)"; head54="$(git -C "$p54" rev-parse HEAD)"
  out54="$(_ms --repo "$p54" --worktree "$ll_wt" --branch sm/ledger-edge --base main --checked-sha "$sha54" --wait-timeout 5 --test "echo '{\"n\":9}' >> '$p54/audit/metrics.jsonl'" 2>&1)"; rc54=$?
  [ "$rc54" -eq 3 ] || { echo "FAIL: (edge) expected rc=3 (MERGE_REJECTED), got $rc54: $out54"; fails=1; }
  echo "$out54" | grep -q "MERGE REJECTED" || { echo "FAIL: (edge) expected the MERGE REJECTED report: $out54"; fails=1; }
  [ "$(git -C "$p54" rev-parse HEAD)" = "$head54" ] && grep -q '"n":9' "$p54/audit/metrics.jsonl" || { echo "FAIL: (edge) repo must be unchanged with the dirty line intact"; fails=1; }

  # ---- Test 55: pin -- merge-sequencer.sh is the ONLY bin/ script that asserts a clean PRIMARY checkout.
  # These are the scripts allowed to inspect 'git status --porcelain'; each checks something else (the maker's
  # worktree, or plugin trees). A NEW script showing up here must be reviewed against the ledger-only-dirt policy.
  status_scripts55="$(cd "$SCRIPT_DIR" && grep -l 'status --porcelain' ./*.sh ./*.py 2>/dev/null | sed 's#^\./##' | sort | tr '\n' ' ')"
  # scope-drift.py is read-only/advisory: it deliberately reports all tracked/untracked dirt
  # against the declared scope; it neither exempts primary ledger dirt nor mutates the checkout.
  [ "$status_scripts55" = "close-out.sh doctor.sh merge-sequencer.sh scope-drift.py verify-gate.sh verify-tools-integrity.sh " ] || { echo "FAIL: set of bin/ scripts that inspect 'git status --porcelain' changed: $status_scripts55 (review each against the primary-checkout ledger-dirt policy, then update this pin)"; fails=1; }

  # ======================= merge-ledger classification (fix round 1) -- Tests 56+ =======================
  # DEFAULT layout (SM_LOOP_STATE/SM_MERGE_LEDGER unset): the merge ledger is <repo>/audit/merge-ledger.jsonl.
  _ms_default() { ( unset SM_LOOP_STATE SM_MERGE_LEDGER; bash "$MS" "$@" ); }
  # _ll_next_task <primary> <n> <branch> -> a further worktree+feature commit on <branch> (sets ll_wt/ll_sha)
  _ll_next_task() {
    ll_wt="$t/wt$2"
    git -C "$1" worktree add -q "$ll_wt" -b "$3" main
    echo "feature-$2" >> "$ll_wt/file.txt"; git -C "$ll_wt" commit -qam "feature $2"
    ll_sha="$(git -C "$ll_wt" rev-parse HEAD)"
  }

  # ---- Test 56 (a): after one merge the default merge ledger is dirty; a SECOND merge commits it (exactly that
  # path, carrying the first merge's SUCCESS line) and succeeds ----
  _ll_setup 56 sm/mled-1
  p56="$ll_primary"
  out56a="$(_ms_default --repo "$p56" --worktree "$ll_wt" --branch sm/mled-1 --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rc56a=$?
  [ "$rc56a" -eq 0 ] || { echo "FAIL: (a) first merge expected rc=0, got $rc56a: $out56a"; fails=1; }
  [ -f "$p56/audit/merge-ledger.jsonl" ] && [ -z "$(git -C "$p56" ls-files audit/merge-ledger.jsonl)" ] || { echo "FAIL: (a) expected an untracked merge ledger after the first merge"; fails=1; }
  _ll_next_task "$p56" 56b sm/mled-2
  out56b="$(_ms_default --repo "$p56" --worktree "$ll_wt" --branch sm/mled-2 --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rc56b=$?
  [ "$rc56b" -eq 0 ] || { echo "FAIL: (a) second merge expected rc=0, got $rc56b: $out56b"; fails=1; }
  [ "$(git -C "$p56" show --name-only --format= HEAD^)" = "audit/merge-ledger.jsonl" ] || { echo "FAIL: (a) audit commit must contain exactly audit/merge-ledger.jsonl: $(git -C "$p56" show --name-only --format= HEAD^ | tr '\n' ' ')"; fails=1; }
  [ "$(git -C "$p56" log -1 --format=%s HEAD^)" = "audit: ledgers right before mled-2 merge" ] || { echo "FAIL: (a) wrong audit commit subject"; fails=1; }
  [ "$(git -C "$p56" show HEAD^:audit/merge-ledger.jsonl | grep -c '"branch": "sm/mled-1".*"reason_code": "SUCCESS"')" = "1" ] || { echo "FAIL: (a) the committed ledger must carry the first merge's SUCCESS line"; fails=1; }
  [ "$(_ll_lines "$p56/audit/merge-ledger.jsonl")" = "2" ] || { echo "FAIL: (a) second merge's own SUCCESS record must be appended (2 lines total)"; fails=1; }
  [ "$(git -C "$p56" rev-parse main)" = "$(git --git-dir="$t/origin-56" rev-parse main)" ] || { echo "FAIL: (a) second merge did not push"; fails=1; }

  # ---- Test 57 (b)/(c): a TRACKED merge ledger that was rewritten / deleted -> rc 2, nothing merged or pushed ----
  for tamper in rewrite delete; do
    _ll_setup "57$tamper" "sm/mled-t-$tamper" mledger
    pt="$ll_primary"
    case "$tamper" in
      rewrite) echo TAMPERED > "$pt/audit/merge-ledger.jsonl" ;;
      delete) rm "$pt/audit/merge-ledger.jsonl" ;;
    esac
    headt="$(git -C "$pt" rev-parse HEAD)"; origint="$(git --git-dir="$t/origin-57$tamper" rev-parse main)"; stt="$(git -C "$pt" status --porcelain)"
    outt="$(_ms_default --repo "$pt" --worktree "$ll_wt" --branch "sm/mled-t-$tamper" --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rct=$?
    [ "$rct" -eq 2 ] || { echo "FAIL: (b/c $tamper) tampered merge ledger expected rc=2, got $rct: $outt"; fails=1; }
    [ "$(git -C "$pt" rev-parse HEAD)" = "$headt" ] && [ "$(git --git-dir="$t/origin-57$tamper" rev-parse main)" = "$origint" ] || { echo "FAIL: (b/c $tamper) nothing may be merged or pushed"; fails=1; }
    [ "$(git -C "$pt" status --porcelain | grep -v '\.secondmate\|\.lock$')" = "$(printf '%s\n' "$stt" | grep -v '\.secondmate\|\.lock$')" ] || { echo "FAIL: (b/c $tamper) repo must be untouched"; fails=1; }
    [ "$(_ll_audit_commits "$pt")" = "0" ] || { echo "FAIL: (b/c $tamper) must not commit a tampered ledger"; fails=1; }
  done

  # ---- Test 58 (d): SM_MERGE_LEDGER override at a DIFFERENT in-repo path keeps the old exclusion: never committed, never refused ----
  _ll_setup 58 sm/mled-o1
  p58="$ll_primary"; o58="$p58/custom/mledger.jsonl"
  out58a="$(SM_MERGE_LEDGER="$o58" _ms --repo "$p58" --worktree "$ll_wt" --branch sm/mled-o1 --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rc58a=$?
  [ "$rc58a" -eq 0 ] || { echo "FAIL: (d) first merge expected rc=0, got $rc58a: $out58a"; fails=1; }
  _ll_next_task "$p58" 58b sm/mled-o2
  out58b="$(SM_MERGE_LEDGER="$o58" _ms --repo "$p58" --worktree "$ll_wt" --branch sm/mled-o2 --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rc58b=$?
  [ "$rc58b" -eq 0 ] || { echo "FAIL: (d) override ledger must not make the second merge refuse, got $rc58b: $out58b"; fails=1; }
  [ "$(_ll_audit_commits "$p58")" = "0" ] && [ -z "$(git -C "$p58" ls-files custom)" ] || { echo "FAIL: (d) the excluded override ledger must never be committed"; fails=1; }
  [ "$(_ll_lines "$o58")" = "2" ] || { echo "FAIL: (d) override ledger should hold both SUCCESS records"; fails=1; }

  # ---- Test 59 (e): SM_STRICT_CLEAN=1, default layout: the ledger stays excluded exactly as before ----
  _ll_setup 59 sm/mled-s1
  p59="$ll_primary"
  out59a="$(SM_STRICT_CLEAN=1 _ms_default --repo "$p59" --worktree "$ll_wt" --branch sm/mled-s1 --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rc59a=$?
  _ll_next_task "$p59" 59b sm/mled-s2
  out59b="$(SM_STRICT_CLEAN=1 _ms_default --repo "$p59" --worktree "$ll_wt" --branch sm/mled-s2 --base main --checked-sha "$ll_sha" --wait-timeout 5 2>&1)"; rc59b=$?
  [ "$rc59a" -eq 0 ] && [ "$rc59b" -eq 0 ] || { echo "FAIL: (e) strict default layout expected rc=0/0, got $rc59a/$rc59b: $out59a $out59b"; fails=1; }
  [ "$(_ll_audit_commits "$p59")" = "0" ] && [ -z "$(git -C "$p59" ls-files audit/merge-ledger.jsonl)" ] || { echo "FAIL: (e) strict mode must not commit the merge ledger"; fails=1; }


  # ======================= PR mode (--via-pr) -- Tests 60+ =======================
  # NO network, NO real GitHub: a fake `gh` on PATH records its argv (calls/N, NUL-separated; calls.log, one line
  # per call), serves canned JSON from fixture files, and its "pr merge" performs the REAL merge inside the local
  # bare origin (so fast-forward is asserted for real). The origin's pre-receive hook REJECTS any push to
  # refs/heads/main: in PR mode refs/heads/main may only move through the fake "pr merge".
  fakebin="$t/fakebin"; mkdir -p "$fakebin" "$t/tmp"
  cat > "$fakebin/gh" <<'FAKEGH_EOF'
#!/usr/bin/env bash
F="${FAKE_GH_DIR:?}"; O="${FAKE_GH_ORIGIN:?}"
mkdir -p "$F/calls"
n=$(( $(cat "$F/n" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$F/n"
printf '%s\0' "$@" > "$F/calls/$n"
a="$*"; printf '%s\n' "${a//$'\n'/ }" >> "$F/calls.log"
case "$1 ${2:-}" in
  "auth status") [ -e "$F/noauth" ] && { echo "You are not logged into any GitHub hosts" >&2; exit 1; }; exit 0;;
  "pr list")
    st=""; while [ $# -gt 0 ]; do [ "$1" = --state ] && st="$2"; shift; done
    if [ -f "$F/list.$st.json" ]; then cat "$F/list.$st.json"; else echo '[]'; fi; exit 0;;
  "pr create")
    hd=""; while [ $# -gt 0 ]; do [ "$1" = --head ] && hd="$2"; [ "$1" = --body-file ] && cp "$2" "$F/body.$n"; shift; done
    [ -e "$F/create_fail" ] && { echo "HTTP 422: create failed" >&2; exit 1; }
    git --git-dir="$O" rev-parse "refs/heads/$hd" > "$F/head" || exit 1
    echo OPEN > "$F/state"
    echo "https://github.com/test/repo/pull/42"; exit 0;;
  "pr checks")
    k=$(( $(cat "$F/checks.n" 2>/dev/null || echo 0) + 1 )); echo "$k" > "$F/checks.n"
    for x in "$@"; do [ "$x" = --required ] && [ -e "$F/required_unsupported" ] && { echo "unknown flag: --required" >&2; exit 1; }; done
    if [ -f "$F/checks.$k.json" ]; then cat "$F/checks.$k.json"; elif [ -f "$F/checks.last.json" ]; then cat "$F/checks.last.json"; else echo '[]'; fi; exit 0;;
  "pr view")
    merge_json=null
    [ ! -f "$F/merged_oid" ] || merge_json="{\"oid\":\"$(cat "$F/merged_oid")\"}"
    printf '{"state":"%s","mergeStateStatus":"%s","headRefOid":"%s","mergeCommit":%s}\n' "$(cat "$F/state" 2>/dev/null || echo OPEN)" "$(cat "$F/mss" 2>/dev/null || echo CLEAN)" "$(cat "$F/view_head" 2>/dev/null || cat "$F/head")" "$merge_json"; exit 0;;
  "pr merge")
    sha=""; while [ $# -gt 0 ]; do [ "$1" = --match-head-commit ] && sha="$2"; shift; done
    [ -e "$F/merge_refuse" ] && { cat "$F/merge_refuse" >&2; exit 1; }
    [ "$sha" = "$(cat "$F/head")" ] || { echo "Head branch was modified. Review and try the merge again." >&2; exit 1; }
    b="$(git --git-dir="$O" rev-parse refs/heads/main)"
    tree="$(git --git-dir="$O" merge-tree --write-tree "$b" "$sha" | sed -n 1p)" || exit 1
    new="$(GIT_AUTHOR_NAME=gh GIT_AUTHOR_EMAIL=gh@x GIT_COMMITTER_NAME=gh GIT_COMMITTER_EMAIL=gh@x git --git-dir="$O" commit-tree "$tree" -p "$b" -p "$sha" -m "Merge pull request #42")" || exit 1
    git --git-dir="$O" update-ref refs/heads/main "$new" "$b" || exit 1
    echo "$new" > "$F/merged_oid"
    echo MERGED > "$F/state"; exit 0;;
  "api repos/{owner}/{repo}/branches/main/protection")
    if [ -f "$F/protection.json" ]; then cat "$F/protection.json"; exit 0; fi
    echo "gh: Not Found (HTTP 404)" >&2; exit 1;;
  "api repos/{owner}/{repo}")
    if [ -f "$F/repo.json" ]; then cat "$F/repo.json"; else echo '{"allow_merge_commit":true,"allow_squash_merge":true,"allow_rebase_merge":true}'; fi; exit 0;;
esac
echo "fake gh: unexpected call: $*" >&2; exit 1
FAKEGH_EOF
  chmod +x "$fakebin/gh"
  cat > "$t/fcalls.py" <<'FCALLS_EOF'
import glob, json, os
def calls(d):
    fs = sorted(glob.glob(d + "/calls/*"), key=lambda p: int(os.path.basename(p)))
    return [[a.decode() for a in open(f, "rb").read().split(b"\0")[:-1]] for f in fs]
def records(path, branch):
    return [r for r in (json.loads(x) for x in open(path) if x.strip()) if r.get("branch") == branch]
FCALLS_EOF
  # PATH holding only what the script needs, deliberately WITHOUT gh (the real gh may be installed on this machine)
  mkdir -p "$t/nogh"
  for _x in git python3 bash env sed cut tr wc sort mktemp cat grep head tail sleep dirname basename rm mkdir ls date uname expr; do
    _p="$(command -v "$_x" 2>/dev/null)" && ln -sf "$_p" "$t/nogh/$_x"
  done

  _fcount() { [ -f "$pr_fake/calls.log" ] && { grep -c "^$1" "$pr_fake/calls.log" || true; } || echo 0; }
  _origin_main() { git --git-dir="$pr_origin" rev-parse main; }
  _msp() {   # PR-mode run: fake gh on PATH, sandboxed TMPDIR, no polling delay, a canary env var that must never leak
    env $pr_unset PATH="$fakebin:$PATH" FAKE_GH_DIR="$pr_fake" FAKE_GH_ORIGIN="$pr_origin" SM_HOLD_LEDGER="$pr_hold" \
      SM_PR_POLL_INTERVAL=0 TMPDIR="$t/tmp" SM_SELFCHECK_SECRET=s3cr3t-canary-value bash "$MS" "$@"
  }
  _pr_run() { _msp --repo "$pr_primary" --worktree "$ll_wt" --branch "$pr_br" --base main --checked-sha "$ll_sha" --wait-timeout 5 --hold-id "$pr_holdid" "$@"; }
  _pr_hold() {   # _pr_hold <sha> <answer|open> -> sets pr_holdid (fresh hold ledger)
    local o tok
    pr_hold="$t/holds-$pr_n.jsonl"; : > "$pr_hold"
    o="$(SM_HOLD_LEDGER="$pr_hold" python3 "$SCRIPT_DIR/hold.py" hold --task "$pr_br" --q "merge?" --sha "$1")"
    pr_holdid="$(printf '%s\n' "$o" | sed -n 1p)"; tok="$(printf '%s\n' "$o" | sed -n 's/^token: //p')"
    [ "$2" != answer ] || SM_HOLD_LEDGER="$pr_hold" python3 "$SCRIPT_DIR/hold.py" answer "$pr_holdid" --token "$tok" --a yes --sha "$1" >/dev/null
  }
  _pr_setup() {   # _pr_setup <n> <branch> [mledger]
    pr_n="$1"; pr_br="$2"; pr_unset=""
    _ll_setup "$1" "$2" "${3:-}"
    pr_primary="$ll_primary"; pr_origin="$t/origin-$1"; pr_fake="$t/fake-$1"
    git -C "$pr_primary" config "url.$pr_origin.insteadOf" "https://github.com/test/repo-$1.git"
    git -C "$pr_primary" remote set-url origin "https://github.com/test/repo-$1.git"
    printf '#!/bin/sh\nwhile read old new ref; do [ "$ref" = refs/heads/main ] && { echo "direct push to main is forbidden in PR mode" >&2; exit 1; }; done\nexit 0\n' > "$pr_origin/hooks/pre-receive"
    chmod +x "$pr_origin/hooks/pre-receive"
    mkdir -p "$pr_fake"; echo '[{"name":"ci","state":"SUCCESS","bucket":"pass"}]' > "$pr_fake/checks.last.json"
    _pr_hold "$ll_sha" answer
    pr_wtn="$(git -C "$pr_primary" worktree list | wc -l | tr -d ' ')"
  }
  # shared "nothing happened" assertions: base not advanced beyond <expected main>, origin main unchanged, no leftovers
  _pr_nothing() {   # _pr_nothing <label> <expected-local-main> <expected-origin-main>
    [ "$(git -C "$pr_primary" rev-parse main)" = "$2" ] || { echo "FAIL: ($1) local base advanced unexpectedly"; fails=1; }
    [ "$(_origin_main)" = "$3" ] || { echo "FAIL: ($1) origin main moved"; fails=1; }
    [ -z "$(ls -A "$t/tmp")" ] || { echo "FAIL: ($1) temp dir not cleaned: $(ls "$t/tmp")"; fails=1; }
    [ "$(git -C "$pr_primary" worktree list | wc -l | tr -d ' ')" = "$pr_wtn" ] || { echo "FAIL: ($1) throwaway worktree left behind"; fails=1; }
    [ ! -d "$lock_default/merge-sequencer.lock" ] || { echo "FAIL: ($1) lock left behind"; fails=1; }
  }

  # ---- Test 60 (1)+(2): PR created with the exact argv; pending, pending, green -> merge commit pinned to the head sha,
  # remote branch deleted, local base fast-forwarded, ledger dirt preserved, SUCCESS has via/pr ----
  _pr_setup 60 sm/pr-happy
  echo '{"n":1}' >> "$pr_primary/audit/metrics.jsonl"     # dirt BEFORE the run -> early audit commit rides the PR
  echo '[{"name":"ci","state":"PENDING","bucket":"pending"}]' > "$pr_fake/checks.1.json"; cp "$pr_fake/checks.1.json" "$pr_fake/checks.2.json"
  out60="$(_pr_run --via-pr --summary "Adds feature 60." --test "echo '{\"n\":9}' >> '$pr_primary/audit/metrics.jsonl'" 2>&1)"; rc60=$?
  [ "$rc60" -eq 0 ] || { echo "FAIL: (60) PR-mode happy path expected rc=0, got $rc60: $out60"; fails=1; }
  echo "$out60" | grep -q "via PR #42" || { echo "FAIL: (60) expected the 'via PR #42' report: $out60"; fails=1; }
  echo "$out60$(cat "$pr_fake/calls.log")" | grep -q 's3cr3t-canary-value' && { echo "FAIL: (60) an env secret leaked into the output/gh argv"; fails=1; }
  python3 - "$t" "$pr_fake" "$ll_sha" "$pr_holdid" "$pr_origin" <<'PY60' || { echo "FAIL: (60) gh argv / PR body / merge call"; fails=1; }
import glob, os, subprocess, sys
t, fake, sha, hold, origin = sys.argv[1:6]
sys.path.insert(0, t)
from fcalls import calls
cs = calls(fake)
cr = [c for c in cs if c[:2] == ["pr", "create"]]
assert len(cr) == 1, cs
o = dict(zip(cr[0][2::2], cr[0][3::2]))
assert set(o) == {"--base", "--head", "--title", "--body-file"} and len(cr[0]) == 10, cr[0]
assert o["--base"] == "main" and o["--head"] == "sm-pr/pr-happy" and o["--title"] == "Merge pr-happy (%s)" % sha[:12], o
body = open(glob.glob(fake + "/body.*")[0]).read()
for want in ("pr-happy", hold, sha, "Adds feature 60.", "merge-sequencer"):
    assert want in body, (want, body)
assert "s3cr3t" not in body
head = open(fake + "/head").read().strip()
mg = [c for c in cs if c[:2] == ["pr", "merge"]]
assert mg == [["pr", "merge", "42", "--merge", "--match-head-commit", head]], mg
assert sum(c[:2] == ["pr", "checks"] for c in cs) == 3, "pending, pending, green = exactly 3 polls"
flat = " ".join(" ".join(c) for c in cs)
assert "--admin" not in flat and "--auto" not in flat and "--delete-branch" not in flat and "--force" not in flat
# the merged tree: P is an ancestor of origin main, merge commit kept the reviewed sha in its lineage
for anc in (head, sha):
    assert subprocess.run(["git", "--git-dir", origin, "merge-base", "--is-ancestor", anc, "main"]).returncode == 0
PY60
  git --git-dir="$pr_origin" rev-parse --verify -q refs/heads/sm-pr/pr-happy >/dev/null && { echo "FAIL: (60) remote branch sm-pr/pr-happy not deleted"; fails=1; }
  [ "$(git -C "$pr_primary" rev-parse main)" = "$(_origin_main)" ] || { echo "FAIL: (60) local base must be fast-forwarded to origin main"; fails=1; }
  [ "$(git -C "$pr_primary" log --format=%s main | grep -c '^audit: ledgers right before pr-happy merge')" = "1" ] || { echo "FAIL: (60) the early audit commit must ride the PR"; fails=1; }
  git --git-dir="$pr_origin" show main:audit/metrics.jsonl | grep -q '"n":1' || { echo "FAIL: (60) committed ledger line missing on origin"; fails=1; }
  git --git-dir="$pr_origin" show main:audit/metrics.jsonl | grep -q '"n":9' && { echo "FAIL: (60) during-gate dirt must not be in the PR"; fails=1; }
  [ "$(tail -n 1 "$pr_primary/audit/metrics.jsonl")" = '{"n":9}' ] && [ "$(_ll_nonlock_status "$pr_primary")" = " M audit/metrics.jsonl" ] || { echo "FAIL: (60) dirty ledger must survive the fast-forward byte-for-byte: $(_ll_nonlock_status "$pr_primary")"; fails=1; }
  python3 - "$t" "$ledger_default" <<'PY60B' || { echo "FAIL: (60) SUCCESS record must carry via/pr/merged_sha"; fails=1; }
import subprocess, sys
sys.path.insert(0, sys.argv[1])
from fcalls import records
r = [x for x in records(sys.argv[2], "sm/pr-happy") if x["reason_code"] == "SUCCESS"]
assert len(r) == 1 and r[0]["via"] == "pr" and r[0]["pr"] == 42 and len(r[0]["merged_sha"]) == 40, r
PY60B
  [ "$(_fcount 'pr create')" = "1" ] && [ "$(_fcount 'pr merge')" = "1" ] || { echo "FAIL: (60) without --audit-followup exactly one PR"; fails=1; }
  echo "$out60" | grep -q "not branch-protected" || { echo "FAIL: (60) protection 404 should be a NOTE"; fails=1; }
  [ -z "$(ls -A "$t/tmp")" ] && [ "$(git -C "$pr_primary" worktree list | wc -l | tr -d ' ')" = "$pr_wtn" ] || { echo "FAIL: (60) leftovers"; fails=1; }

  # ---- Test 61 (3): a required check is red -> exit 10, NO merge call, base untouched, PR_CHECKS_FAILED ----
  _pr_setup 61 sm/pr-red
  echo '{"n":1}' >> "$pr_primary/audit/metrics.jsonl"
  main61="$(git -C "$pr_primary" rev-parse main)"; origin61="$(_origin_main)"
  echo '[{"name":"unit-tests","state":"FAILURE","bucket":"fail"},{"name":"lint","state":"SUCCESS","bucket":"pass"}]' > "$pr_fake/checks.last.json"
  out61="$(_pr_run --via-pr 2>&1)"; rc61=$?
  [ "$rc61" -eq 10 ] || { echo "FAIL: (61) red check expected rc=10, got $rc61: $out61"; fails=1; }
  echo "$out61" | grep -q "unit-tests" && ! echo "$out61" | grep -q "lint" || { echo "FAIL: (61) failing check NAMES (only the failing ones) must be reported: $out61"; fails=1; }
  [ "$(_fcount 'pr merge')" = "0" ] || { echo "FAIL: (61) merge must never be called"; fails=1; }
  [ "$(_ledger_count sm/pr-red PR_CHECKS_FAILED)" = "1" ] || { echo "FAIL: (61) expected one PR_CHECKS_FAILED record"; fails=1; }
  [ "$(git -C "$pr_primary" rev-list --count "$main61..main")" = "1" ] && [ "$(git -C "$pr_primary" log -1 --format=%s main)" = "audit: ledgers right before pr-red merge" ] || { echo "FAIL: (61) base may only gain the increment-1 audit commit"; fails=1; }
  _pr_nothing 61 "$(git -C "$pr_primary" rev-parse main)" "$origin61"

  # ---- Test 62 (4): checks pending past --pr-timeout -> exit 11, PR left open, nothing merged ----
  _pr_setup 62 sm/pr-slow
  main62="$(git -C "$pr_primary" rev-parse main)"; origin62="$(_origin_main)"
  echo '[{"name":"ci","state":"PENDING","bucket":"pending"}]' > "$pr_fake/checks.last.json"
  out62="$(_pr_run --via-pr --pr-timeout 1 2>&1)"; rc62=$?
  [ "$rc62" -eq 11 ] || { echo "FAIL: (62) timeout expected rc=11, got $rc62: $out62"; fails=1; }
  [ "$(_fcount 'pr merge')" = "0" ] && [ "$(_fcount 'pr create')" = "1" ] || { echo "FAIL: (62) PR created, never merged"; fails=1; }
  [ "$(_ledger_count sm/pr-slow PR_TIMEOUT)" = "1" ] || { echo "FAIL: (62) expected PR_TIMEOUT record"; fails=1; }
  git --git-dir="$pr_origin" rev-parse --verify -q refs/heads/sm-pr/pr-slow >/dev/null || { echo "FAIL: (62) the open PR's branch must stay"; fails=1; }
  _pr_nothing 62 "$main62" "$origin62"

  # ---- Test 63 (5): hold mismatch / unanswered / unknown -> exit 1 HOLD_MISMATCH before ANY mutation; BRANCH_MISMATCH still works ----
  _pr_setup 63 sm/pr-hold
  echo '{"n":1}' >> "$pr_primary/audit/metrics.jsonl"
  main63="$(git -C "$pr_primary" rev-parse main)"; origin63="$(_origin_main)"
  for hv in wrongsha unanswered unknown; do
    case "$hv" in
      wrongsha) _pr_hold "0000000000000000000000000000000000000001" answer ;;
      unanswered) _pr_hold "$ll_sha" open ;;
      unknown) : > "$pr_hold" ;;
    esac
    out63="$(_pr_run --via-pr 2>&1)"; rc63=$?
    [ "$rc63" -eq 1 ] || { echo "FAIL: (63/$hv) expected rc=1, got $rc63: $out63"; fails=1; }
    echo "$out63" | grep -q "REFUSE: hold" || { echo "FAIL: (63/$hv) expected the hold refusal: $out63"; fails=1; }
    [ "$(grep -vc '^auth status' "$pr_fake/calls.log" || true)" = "0" ] || { echo "FAIL: (63/$hv) no PR/gh activity allowed: $(cat "$pr_fake/calls.log")"; fails=1; }
    [ "$(git --git-dir="$pr_origin" for-each-ref refs/heads | wc -l | tr -d ' ')" = "1" ] || { echo "FAIL: (63/$hv) nothing may be pushed"; fails=1; }
    _pr_nothing "63/$hv" "$main63" "$origin63"
  done
  [ "$(_ledger_count sm/pr-hold HOLD_MISMATCH)" = "3" ] || { echo "FAIL: (63) expected 3 HOLD_MISMATCH records"; fails=1; }
  _pr_hold "$ll_sha" answer
  git -C "$pr_primary" branch sm/pr-other main
  out63b="$(_msp --repo "$pr_primary" --worktree "$ll_wt" --branch sm/pr-other --base main --checked-sha "$ll_sha" --wait-timeout 5 --hold-id "$pr_holdid" --via-pr 2>&1)"; rc63b=$?
  [ "$rc63b" -eq 1 ] && [ "$(_ledger_count sm/pr-other BRANCH_MISMATCH)" = "1" ] || { echo "FAIL: (63) --branch not at the checked sha must still give BRANCH_MISMATCH rc=1, got $rc63b: $out63b"; fails=1; }
  [ "$(grep -vc '^auth status' "$pr_fake/calls.log" || true)" = "0" ] || { echo "FAIL: (63) BRANCH_MISMATCH must not reach gh"; fails=1; }

  # ---- Test 64 (6): legacy mode makes NO gh call at all (fake gh on PATH, hold flags ignored), pushes directly ----
  _ll_setup 64 sm/pr-legacy
  pr_fake="$t/fake-64"; mkdir -p "$pr_fake"
  out64="$(env -u SM_MERGE_VIA_PR PATH="$fakebin:$PATH" FAKE_GH_DIR="$pr_fake" FAKE_GH_ORIGIN="$t/origin-64" bash "$MS" --repo "$ll_primary" --worktree "$ll_wt" --branch sm/pr-legacy --base main --checked-sha "$ll_sha" --wait-timeout 5 --hold-id ignored --summary ignored 2>&1)"; rc64=$?
  [ "$rc64" -eq 0 ] || { echo "FAIL: (64) legacy expected rc=0, got $rc64: $out64"; fails=1; }
  [ ! -e "$pr_fake/n" ] || { echo "FAIL: (64) legacy mode must never call gh: $(cat "$pr_fake/calls.log")"; fails=1; }
  [ "$(git -C "$ll_primary" rev-parse main)" = "$(git --git-dir="$t/origin-64" rev-parse main)" ] && echo "$out64" | grep -q "(pushed to origin)" || { echo "FAIL: (64) legacy must push main directly"; fails=1; }
  python3 - "$t" "$ledger_default" <<'PY64' || { echo "FAIL: (64) legacy SUCCESS record must not carry via/pr"; fails=1; }
import sys
sys.path.insert(0, sys.argv[1])
from fcalls import records
r = records(sys.argv[2], "sm/pr-legacy")
assert len(r) == 1 and "via" not in r[0] and "pr" not in r[0], r
PY64

  # ---- Test 65 (7): gh missing / unauthenticated / no --hold-id / non-github origin -> exit 2 BEFORE any side effect ----
  _pr_setup 65 sm/pr-nogh
  echo '{"n":1}' >> "$pr_primary/audit/metrics.jsonl"
  main65="$(git -C "$pr_primary" rev-parse main)"; origin65="$(_origin_main)"; st65="$(git -C "$pr_primary" status --porcelain | sort)"
  _p65_untouched() {
    [ "$(git -C "$pr_primary" status --porcelain | sort)" = "$st65" ] || { echo "FAIL: (65/$1) repo must be untouched"; fails=1; }
    [ -z "$(git --git-dir="$pr_origin" for-each-ref refs/heads | grep -v 'refs/heads/main$')" ] || { echo "FAIL: (65/$1) nothing may be pushed"; fails=1; }
    [ "$(grep -c . "$ledger_default" 2>/dev/null | head -n1)" = "$p65_ledger" ] || { echo "FAIL: (65/$1) no ledger record for a precondition failure"; fails=1; }
    _pr_nothing "65/$1" "$main65" "$origin65"
  }
  p65_ledger="$(grep -c . "$ledger_default" 2>/dev/null | head -n1)"
  PATH="$t/nogh" command -v gh >/dev/null 2>&1 && { echo "FAIL: (65) test setup: gh still resolvable on the stripped PATH"; fails=1; }
  out65a="$(env PATH="$t/nogh" SM_HOLD_LEDGER="$pr_hold" TMPDIR="$t/tmp" "$(command -v bash)" "$MS" --repo "$pr_primary" --worktree "$ll_wt" --branch "$pr_br" --base main --checked-sha "$ll_sha" --wait-timeout 5 --hold-id "$pr_holdid" --via-pr 2>&1)"; rc65a=$?
  [ "$rc65a" -eq 2 ] && echo "$out65a" | grep -q "needs the GitHub CLI 'gh'" || { echo "FAIL: (65) gh missing expected rc=2 + message, got $rc65a: $out65a"; fails=1; }
  _p65_untouched nogh
  touch "$pr_fake/noauth"
  out65b="$(_pr_run --via-pr 2>&1)"; rc65b=$?
  [ "$rc65b" -eq 2 ] && echo "$out65b" | grep -q "not authenticated" && [ "$(grep -vc '^auth status' "$pr_fake/calls.log" || true)" = "0" ] || { echo "FAIL: (65) unauthenticated expected rc=2 and only 'auth status', got $rc65b: $out65b"; fails=1; }
  _p65_untouched noauth
  rm -f "$pr_fake/noauth"
  out65c="$(_msp --repo "$pr_primary" --worktree "$ll_wt" --branch "$pr_br" --base main --checked-sha "$ll_sha" --wait-timeout 5 --via-pr 2>&1)"; rc65c=$?
  [ "$rc65c" -eq 2 ] && echo "$out65c" | grep -q "needs --hold-id" || { echo "FAIL: (65) missing --hold-id expected rc=2, got $rc65c: $out65c"; fails=1; }
  _p65_untouched nohold
  _ll_setup 65d sm/pr-plain
  out65d="$(PATH="$fakebin:$PATH" FAKE_GH_DIR="$t/fake-65d" FAKE_GH_ORIGIN="$t/origin-65d" bash "$MS" --repo "$ll_primary" --worktree "$ll_wt" --branch sm/pr-plain --base main --checked-sha "$ll_sha" --wait-timeout 5 --hold-id h1 --via-pr 2>&1)"; rc65d=$?
  [ "$rc65d" -eq 2 ] && echo "$out65d" | grep -q "origin' remote on github.com" || { echo "FAIL: (65) non-github origin expected rc=2, got $rc65d: $out65d"; fails=1; }

  # ---- Test 65e: origin HOST must be exactly github.com (no hook, no bypass): refused forms -> rc 2 with NOTHING touched
  # (dirty ledger stays uncommitted = no audit commit, no FETCH_HEAD = no fetch, no ledger line, no lock/temp); accepted forms pass the check ----
  _pr_setup 65e sm/pr-host
  echo '{"n":1}' >> "$pr_primary/audit/metrics.jsonl"
  main65e="$(git -C "$pr_primary" rev-parse main)"; st65e="$(git -C "$pr_primary" status --porcelain | sort)"
  ledger65e="$(grep -c . "$ledger_default" 2>/dev/null | head -n1)"
  for u65 in https://evilgithub.com/o/r.git https://github.com.evil.example/o/r https://notgithub.com/o/r notgithub.com:o/r git@notgithub.com:o/r.git \
             github.com.evil.example:o/r https://github.com@evil.example/x https://evil.example/github.com/x https://github.com:evil/o/r \
             https://github.com/ ssh://git@evilgithub.com/o/r.git ssh://github.com.evil.example/o/r http://github.com/o/r git://github.com/o/r.git \
             "file://$t/github.com/o/r" "$t/github.com/o/r.git" ./github.com:o/r /github.com:o/r "x/github.com:o/r" github.com: github.com ""; do
    git -C "$pr_primary" config remote.origin.url "$u65"
    out65e="$(_pr_run --via-pr 2>&1)"; rc65e=$?
    [ "$rc65e" -eq 2 ] && echo "$out65e" | grep -q "origin' remote on github.com" || { echo "FAIL: (65e) origin '$u65' expected rc=2 + host message, got $rc65e: $out65e"; fails=1; }
    [ "$(git -C "$pr_primary" rev-parse main)" = "$main65e" ] && [ "$(git -C "$pr_primary" status --porcelain | sort)" = "$st65e" ] || { echo "FAIL: (65e) origin '$u65': an audit commit/dirt change happened"; fails=1; }
    [ ! -e "$(git -C "$pr_primary" rev-parse --git-dir)/FETCH_HEAD" ] || { echo "FAIL: (65e) origin '$u65': a fetch happened"; fails=1; }
    [ "$(grep -c . "$ledger_default" 2>/dev/null | head -n1)" = "$ledger65e" ] || { echo "FAIL: (65e) origin '$u65': a ledger line was written"; fails=1; }
    [ ! -d "$lock_default/merge-sequencer.lock" ] && [ -z "$(ls -A "$t/tmp")" ] || { echo "FAIL: (65e) origin '$u65': lock/temp left behind"; fails=1; }
  done
  for u65 in https://github.com/o/r.git https://GitHub.com/o/r https://user:tok@github.com/o/r.git https://github.com:443/o/r ssh://git@github.com/o/r.git \
             ssh://git@github.com:22/o/r ssh://github.com/o/r git@github.com:o/r.git github.com:o/r GITHUB.COM:o/r; do
    _pr_origin_ok "$u65" || { echo "FAIL: (65e) origin '$u65' must be accepted"; fails=1; }
  done

  # ---- Test 66 (8): BEHIND / not protected / protection present / required review outstanding -> exit 12, NO merge ----
  for v in behind-unprotected behind-protected blocked refused moved; do
    _pr_setup "66$v" "sm/pr-m-$v"
    main66="$(git -C "$pr_primary" rev-parse main)"; origin66="$(_origin_main)"
    case "$v" in
      behind-unprotected) echo BEHIND > "$pr_fake/mss" ;;
      behind-protected) echo BEHIND > "$pr_fake/mss"; echo '{"required_status_checks":{"strict":true}}' > "$pr_fake/protection.json" ;;
      blocked) echo BLOCKED > "$pr_fake/mss" ;;
      refused) echo "GraphQL: At least 1 approving review is required by reviewers with write access. (mergePullRequest)" > "$pr_fake/merge_refuse" ;;
      moved) echo 1111111111111111111111111111111111111111 > "$pr_fake/view_head" ;;
    esac
    out66="$(_pr_run --via-pr 2>&1)"; rc66=$?
    [ "$rc66" -eq 12 ] || { echo "FAIL: (66/$v) expected rc=12, got $rc66: $out66"; fails=1; }
    [ "$(_ledger_count "sm/pr-m-$v" PR_MERGE_REFUSED)" = "1" ] || { echo "FAIL: (66/$v) expected PR_MERGE_REFUSED"; fails=1; }
    case "$v" in
      behind-unprotected) echo "$out66" | grep -q "not branch-protected" && echo "$out66" | grep -q "mergeStateStatus=BEHIND" || { echo "FAIL: (66/$v) message: $out66"; fails=1; } ;;
      behind-protected) echo "$out66" | grep -q "is branch-protected" || { echo "FAIL: (66/$v) protection NOTE missing: $out66"; fails=1; } ;;
      blocked) echo "$out66" | grep -q "not mergeable" || { echo "FAIL: (66/$v) message: $out66"; fails=1; } ;;
      moved) echo "$out66" | grep -q "head moved" || { echo "FAIL: (66/$v) message: $out66"; fails=1; } ;;
      refused) echo "$out66" | grep -q "At least 1 approving review is required" || { echo "FAIL: (66/$v) gh's reason text must be shown: $out66"; fails=1; }
               [ "$(_fcount 'pr merge')" = "1" ] || { echo "FAIL: (66/$v) exactly one (refused) merge attempt, no retry/override"; fails=1; } ;;
    esac
    [ "$v" = refused ] || [ "$(_fcount 'pr merge')" = "0" ] || { echo "FAIL: (66/$v) merge must not be attempted"; fails=1; }
    grep -q -- '--admin\|--auto' "$pr_fake/calls.log" && { echo "FAIL: (66/$v) never --admin/--auto"; fails=1; }
    _pr_nothing "66/$v" "$main66" "$origin66"
  done

  # ---- Test 67 (9): adoption / idempotency / crash recovery ----
  _pr_setup 67 sm/pr-adopt
  echo '[{"name":"ci","state":"PENDING","bucket":"pending"}]' > "$pr_fake/checks.last.json"
  out67a="$(_pr_run --via-pr --pr-timeout 0 2>&1)"; rc67a=$?
  [ "$rc67a" -eq 11 ] || { echo "FAIL: (67) first run expected rc=11, got $rc67a: $out67a"; fails=1; }
  head67="$(cat "$pr_fake/head")"
  echo "[{\"number\":42,\"headRefOid\":\"$head67\"}]" > "$pr_fake/list.open.json"
  echo '[{"name":"ci","state":"SUCCESS","bucket":"pass"}]' > "$pr_fake/checks.last.json"
  out67b="$(_pr_run --via-pr 2>&1)"; rc67b=$?
  [ "$rc67b" -eq 0 ] || { echo "FAIL: (67) adoption expected rc=0, got $rc67b: $out67b"; fails=1; }
  [ "$(_fcount 'pr create')" = "1" ] || { echo "FAIL: (67) adopted PR must not be created a second time"; fails=1; }
  grep -q "^pr merge 42 --merge --match-head-commit $head67\$" "$pr_fake/calls.log" || { echo "FAIL: (67) adopted PR must be merged at its exact head"; fails=1; }
  echo "$out67b" | grep -q "adopting the open PR #42" || { echo "FAIL: (67) adoption NOTE missing: $out67b"; fails=1; }
  [ "$(git -C "$pr_primary" rev-parse main)" = "$(_origin_main)" ] || { echo "FAIL: (67) base not fast-forwarded after adoption"; fails=1; }
  # invalid open PR head (extra NON-ledger file) -> refused, nothing created/merged
  _pr_setup 67b sm/pr-bad
  echo '[{"name":"ci","state":"PENDING","bucket":"pending"}]' > "$pr_fake/checks.last.json"
  _pr_run --via-pr --pr-timeout 0 >/dev/null 2>&1
  evil_tree="$(GIT_INDEX_FILE="$t/idx67" git --git-dir="$pr_origin" read-tree sm-pr/pr-bad && blob="$(echo evil | git --git-dir="$pr_origin" hash-object -w --stdin)" && GIT_INDEX_FILE="$t/idx67" git --git-dir="$pr_origin" update-index --add --cacheinfo "100644,$blob,evil.txt" && GIT_INDEX_FILE="$t/idx67" git --git-dir="$pr_origin" write-tree)"
  evil="$(GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x@x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x@x git --git-dir="$pr_origin" commit-tree "$evil_tree" -p "$(cat "$pr_fake/head")" -m "sneaky")"
  git --git-dir="$pr_origin" update-ref refs/heads/sm-pr/pr-bad "$evil"; echo "$evil" > "$pr_fake/head"
  echo "[{\"number\":42,\"headRefOid\":\"$evil\"}]" > "$pr_fake/list.open.json"
  origin67="$(_origin_main)"; main67="$(git -C "$pr_primary" rev-parse main)"
  out67c="$(_pr_run --via-pr --pr-timeout 2 2>&1)"; rc67c=$?
  [ "$rc67c" -eq 12 ] || { echo "FAIL: (67) PR head with a foreign file expected rc=12, got $rc67c: $out67c"; fails=1; }
  [ "$(_fcount 'pr create')" = "1" ] && [ "$(_fcount 'pr merge')" = "0" ] || { echo "FAIL: (67) invalid adoption: no second create, no merge"; fails=1; }
  _pr_nothing "67/bad" "$main67" "$origin67"
  # remote branch exists without an open PR -> refused, never overwritten
  _pr_setup 67c sm/pr-stale
  git --git-dir="$pr_origin" update-ref refs/heads/sm-pr/pr-stale "$(_origin_main)"
  out67d="$(_pr_run --via-pr 2>&1)"; rc67d=$?
  [ "$rc67d" -eq 12 ] && echo "$out67d" | grep -q "already exists on origin without an open PR" || { echo "FAIL: (67) stale remote branch expected rc=12, got $rc67d: $out67d"; fails=1; }
  [ "$(_fcount 'pr create')" = "0" ] || { echo "FAIL: (67) stale branch: no PR may be created"; fails=1; }
  # already MERGED PR (crash after the merge): success without re-merging, base synced, SUCCESS logged with that PR number
  _pr_setup 67d sm/pr-done
  git -C "$pr_primary" push -q origin "$ll_sha:refs/heads/sm/pr-done"
  mt67="$(git --git-dir="$pr_origin" merge-tree --write-tree main "$ll_sha" | sed -n 1p)"
  m67="$(GIT_AUTHOR_NAME=gh GIT_AUTHOR_EMAIL=gh@x GIT_COMMITTER_NAME=gh GIT_COMMITTER_EMAIL=gh@x git --git-dir="$pr_origin" commit-tree "$mt67" -p "$(_origin_main)" -p "$ll_sha" -m "Merge pull request #7")"
  git --git-dir="$pr_origin" update-ref refs/heads/main "$m67"
  echo "[{\"number\":7,\"headRefOid\":\"$ll_sha\",\"mergeCommit\":{\"oid\":\"$m67\"}}]" > "$pr_fake/list.merged.json"
  out67e="$(_pr_run --via-pr 2>&1)"; rc67e=$?
  [ "$rc67e" -eq 0 ] && [ "$(_fcount 'pr create')" = "0" ] && [ "$(_fcount 'pr merge')" = "0" ] || { echo "FAIL: (67) already-merged PR expected rc=0 and no create/merge, got $rc67e: $out67e"; fails=1; }
  [ "$(git -C "$pr_primary" rev-parse main)" = "$m67" ] || { echo "FAIL: (67) local base must be synced to the merged PR"; fails=1; }
  python3 - "$t" "$ledger_default" <<'PY67' || { echo "FAIL: (67) SUCCESS must reference PR #7"; fails=1; }
import sys
sys.path.insert(0, sys.argv[1])
from fcalls import records
r = [x for x in records(sys.argv[2], "sm/pr-done") if x["reason_code"] == "SUCCESS"]
assert len(r) == 1 and r[0]["pr"] == 7 and r[0]["via"] == "pr", r
PY67

  # ---- Test 68 (10): a foreign unpushed commit on local base -> exit 2, nothing pushed/opened ----
  _pr_setup 68 sm/pr-foreign
  echo foreign > "$pr_primary/foreign.txt"; git -C "$pr_primary" add foreign.txt; git -C "$pr_primary" commit -q -m "local only work"
  foreign68="$(git -C "$pr_primary" rev-parse HEAD)"; origin68="$(_origin_main)"
  out68="$(_pr_run --via-pr 2>&1)"; rc68=$?
  [ "$rc68" -eq 2 ] && echo "$out68" | grep -q "1 unpushed commit(s)" && echo "$out68" | grep -q "${foreign68:0:12}" || { echo "FAIL: (68) foreign commit expected rc=2 naming count+sha, got $rc68: $out68"; fails=1; }
  [ "$(_fcount 'pr create')" = "0" ] && [ -z "$(git --git-dir="$pr_origin" for-each-ref refs/heads | grep -v 'refs/heads/main$')" ] || { echo "FAIL: (68) nothing may be pushed/opened"; fails=1; }
  [ "$(_ledger_count sm/pr-foreign PR_PUSH_FAILED)" = "0" ] || { echo "FAIL: (68) precondition failures are never logged"; fails=1; }
  _pr_nothing 68 "$foreign68" "$origin68"

  # ---- Test 69 (11): --audit-followup opens exactly ONE extra audit-only PR carrying the SUCCESS line ----
  _pr_setup 69 sm/pr-audit mledger
  pr_unset="-u SM_LOOP_STATE -u SM_MERGE_LEDGER"
  out69="$(_pr_run --via-pr --audit-followup 2>&1)"; rc69=$?
  [ "$rc69" -eq 0 ] || { echo "FAIL: (69) --audit-followup expected rc=0, got $rc69: $out69"; fails=1; }
  [ "$(_fcount 'pr create')" = "2" ] && [ "$(_fcount 'pr merge')" = "2" ] || { echo "FAIL: (69) exactly 2 PRs expected: $(cat "$pr_fake/calls.log")"; fails=1; }
  python3 - "$t" "$pr_fake" <<'PY69' || { echo "FAIL: (69) second PR must be the audit-only PR"; fails=1; }
import sys
sys.path.insert(0, sys.argv[1])
from fcalls import calls
cr = [c for c in calls(sys.argv[2]) if c[:2] == ["pr", "create"]]
o = dict(zip(cr[1][2::2], cr[1][3::2]))
assert o["--head"] == "sm-pr/audit-pr-audit" and o["--title"] == "audit: ledgers after pr-audit merge" and o["--base"] == "main", o
PY69
  grep -q "Audit-only" "$pr_fake"/body.* || { echo "FAIL: (69) audit PR body missing"; fails=1; }
  git --git-dir="$pr_origin" show main:audit/merge-ledger.jsonl | grep -q '"branch": "sm/pr-audit".*"reason_code": "SUCCESS"' || { echo "FAIL: (69) the task's SUCCESS line must land on origin via the audit PR"; fails=1; }
  [ "$(git -C "$pr_primary" rev-parse main)" = "$(_origin_main)" ] || { echo "FAIL: (69) base must end fast-forwarded"; fails=1; }
  [ -z "$(git --git-dir="$pr_origin" for-each-ref refs/heads | grep -v 'refs/heads/main$')" ] || { echo "FAIL: (69) both remote branches must be deleted"; fails=1; }
  pr_unset=""

  # ---- Test 70 (12): merge commits disallowed -> exit 12 (no merge); explicit SM_PR_MERGE_METHOD=squash override uses --squash ----
  _pr_setup 70 sm/pr-nomc
  echo '{"allow_merge_commit":false,"allow_squash_merge":true,"allow_rebase_merge":true}' > "$pr_fake/repo.json"
  main70="$(git -C "$pr_primary" rev-parse main)"; origin70="$(_origin_main)"
  out70="$(_pr_run --via-pr 2>&1)"; rc70=$?
  [ "$rc70" -eq 12 ] && echo "$out70" | grep -q "does not allow the 'merge' merge method" && [ "$(_fcount 'pr merge')" = "0" ] || { echo "FAIL: (70) merge commits disallowed expected rc=12 / no merge, got $rc70: $out70"; fails=1; }
  _pr_nothing 70 "$main70" "$origin70"
  _pr_setup 70b sm/pr-squash
  out70b="$(SM_PR_MERGE_METHOD=squash _pr_run --via-pr 2>&1)"; rc70b=$?
  [ "$rc70b" -eq 0 ] && grep -q "^pr merge 42 --squash --match-head-commit" "$pr_fake/calls.log" && echo "$out70b" | grep -q "breaks the exact-SHA lineage" || { echo "FAIL: (70) explicit squash override expected rc=0 + --squash + warning, got $rc70b: $out70b"; fails=1; }
  [ "$(SM_PR_MERGE_METHOD=bogus _pr_run --via-pr >/dev/null 2>&1; echo $?)" = "2" ] || { echo "FAIL: (70) bogus SM_PR_MERGE_METHOD must be rejected rc=2"; fails=1; }

  # ---- Test 71 (13): quotes / $(...) / backticks / newlines / control chars in --summary and --message arrive as data; nothing executes ----
  _pr_setup 71 sm/pr-inj
  canary71="$t/canary-71"
  inj71="$(printf 'q'"'"'uote "dq" $(touch %s) `touch %s` ; touch %s\nline2 $HOME \\n end\001\033[31mZ' "$canary71" "$canary71" "$canary71")"
  msg71='msg $(touch '"$canary71"') `touch '"$canary71"'`'
  out71="$(_pr_run --via-pr --summary "$inj71" --message "$msg71" 2>&1)"; rc71=$?
  [ "$rc71" -eq 0 ] || { echo "FAIL: (71) injection run expected rc=0, got $rc71: $out71"; fails=1; }
  [ ! -e "$canary71" ] || { echo "FAIL: (71) INJECTION: the canary file exists -- something executed"; fails=1; }
  python3 - "$t" "$pr_fake" "$canary71" <<'PY71' || { echo "FAIL: (71) summary must arrive as data in the body file (control chars stripped, newlines kept)"; fails=1; }
import glob, sys
sys.path.insert(0, sys.argv[1])
from fcalls import calls
body = open(glob.glob(sys.argv[2] + "/body.*")[0]).read()
c = sys.argv[3]
assert "q'uote \"dq\" $(touch %s) `touch %s` ; touch %s\nline2 $HOME \\n end[31mZ" % (c, c, c) in body, body
assert "\x01" not in body and "\x1b" not in body
cr = [x for x in calls(sys.argv[2]) if x[:2] == ["pr", "create"]][0]
assert "$(" not in " ".join(cr) and "`" not in " ".join(cr), cr
PY71
  [ -n "$(git --git-dir="$pr_origin" log --format=%s main | grep -F "$msg71")" ] || { echo "FAIL: (71) --message must reach the merge commit literally: $(git --git-dir="$pr_origin" log --format=%s main | head -5 | tr '\n' '|')"; fails=1; }
  for bad in 'x;touch '"$canary71" 'a b' '$(id)'; do
    [ "$(_pr_run --via-pr --hold-id "$bad" >/dev/null 2>&1; echo $?)" = "2" ] || { echo "FAIL: (71) hold id '$bad' must be rejected rc=2"; fails=1; }
  done
  long71="$(python3 -c 'print("x"*501)')"
  [ "$(_pr_run --via-pr --summary "$long71" >/dev/null 2>&1; echo $?)" = "2" ] || { echo "FAIL: (71) --summary over 500 chars must be rejected rc=2"; fails=1; }
  [ ! -e "$canary71" ] || { echo "FAIL: (71) INJECTION via hold id"; fails=1; }

  # ---- Test 72 (14): per-repo git config default, --direct / SM_MERGE_VIA_PR overrides, flag conflict, strict + preflight combos ----
  _pr_setup 72 sm/pr-cfg
  git -C "$pr_primary" config --bool secondmate.mergeViaPr true
  echo '[{"name":"ci","state":"SUCCESS","bucket":"pass"}]' > "$pr_fake/checks.last.json"; touch "$pr_fake/required_unsupported"
  out72="$(env -u SM_MERGE_VIA_PR PATH="$fakebin:$PATH" FAKE_GH_DIR="$pr_fake" FAKE_GH_ORIGIN="$pr_origin" SM_HOLD_LEDGER="$pr_hold" SM_PR_POLL_INTERVAL=0 TMPDIR="$t/tmp" bash "$MS" --repo "$pr_primary" --worktree "$ll_wt" --branch "$pr_br" --base main --checked-sha "$ll_sha" --wait-timeout 5 --hold-id "$pr_holdid" 2>&1)"; rc72=$?
  [ "$rc72" -eq 0 ] && [ "$(_fcount 'pr create')" = "1" ] && echo "$out72" | grep -q "via PR" || { echo "FAIL: (72) git-config default must select PR mode, got $rc72: $out72"; fails=1; }
  grep -q '^pr checks 42 --required' "$pr_fake/calls.log" && grep -q '^pr checks 42 --json' "$pr_fake/calls.log" || { echo "FAIL: (72) --required unsupported must fall back to plain checks"; fails=1; }
  for how in direct env0 both; do
    _pr_setup "72$how" "sm/pr-cfg-$how"
    git -C "$pr_primary" config --bool secondmate.mergeViaPr true
    rm -f "$pr_origin/hooks/pre-receive"
    case "$how" in
      direct) out72b="$(_pr_run --direct 2>&1)"; rc72b=$? ;;
      env0) out72b="$(SM_MERGE_VIA_PR=0 _pr_run 2>&1)"; rc72b=$? ;;
      both) out72b="$(_pr_run --direct --via-pr 2>&1)"; rc72b=$? ;;
    esac
    if [ "$how" = both ]; then
      [ "$rc72b" -eq 2 ] && [ ! -e "$pr_fake/n" ] || { echo "FAIL: (72/$how) --direct with --via-pr expected rc=2, got $rc72b: $out72b"; fails=1; }
    else
      [ "$rc72b" -eq 0 ] && [ ! -e "$pr_fake/n" ] && [ "$(git -C "$pr_primary" rev-parse main)" = "$(_origin_main)" ] && echo "$out72b" | grep -q "(pushed to origin)" || { echo "FAIL: (72/$how) must be the direct push with no gh call, got $rc72b: $out72b"; fails=1; }
    fi
  done
  _pr_setup 72env sm/pr-cfg-env
  out72c="$(SM_MERGE_VIA_PR=1 _pr_run 2>&1)"; rc72c=$?
  [ "$rc72c" -eq 0 ] && [ "$(_fcount 'pr create')" = "1" ] || { echo "FAIL: (72) SM_MERGE_VIA_PR=1 must select PR mode, got $rc72c: $out72c"; fails=1; }
  _pr_setup 72strict sm/pr-cfg-strict
  out72d="$(_pr_run --via-pr --preflight-only 2>&1)"; rc72d=$?
  [ "$rc72d" -eq 8 ] && [ ! -e "$pr_fake/n" ] || { echo "FAIL: (72) --preflight-only with --via-pr must stay read-only (rc 8, no gh), got $rc72d: $out72d"; fails=1; }
  out72e="$(SM_STRICT_CLEAN=1 _pr_run --via-pr 2>&1)"; rc72e=$?
  [ "$rc72e" -eq 0 ] && [ "$(_fcount 'pr merge')" = "1" ] || { echo "FAIL: (72) SM_STRICT_CLEAN=1 + --via-pr must work on a clean repo, got $rc72e: $out72e"; fails=1; }
  # global: no gh call in any scenario ever used a privileged / destructive flag
  cat "$t"/fake-*/calls.log 2>/dev/null | grep -q -- '--admin\|--auto\|--force\|--delete-branch' && { echo "FAIL: (72) a gh call used a forbidden flag"; fails=1; }

  # ---- Test 73: SIGTERM while waiting for checks -> lock released, temp dir removed, killed-by-signal status (143), base untouched ----
  _pr_setup 73 sm/pr-sig
  echo '[{"name":"ci","state":"PENDING","bucket":"pending"}]' > "$pr_fake/checks.last.json"
  main73="$(git -C "$pr_primary" rev-parse main)"; origin73="$(_origin_main)"
  env PATH="$fakebin:$PATH" FAKE_GH_DIR="$pr_fake" FAKE_GH_ORIGIN="$pr_origin" SM_HOLD_LEDGER="$pr_hold" SM_PR_POLL_INTERVAL=1 TMPDIR="$t/tmp" \
    bash "$MS" --repo "$pr_primary" --worktree "$ll_wt" --branch "$pr_br" --base main --checked-sha "$ll_sha" --wait-timeout 5 --hold-id "$pr_holdid" --via-pr --pr-timeout 600 >/dev/null 2>&1 &
  sig73=$!
  i73=0; while [ ! -f "$pr_fake/checks.n" ] && [ "$i73" -lt 150 ]; do sleep 0.2; i73=$((i73+1)); done
  kill -TERM "$sig73" 2>/dev/null; wait "$sig73" 2>/dev/null; rc73=$?
  [ "$rc73" -eq 143 ] || { echo "FAIL: (73) SIGTERM expected status 143, got $rc73"; fails=1; }
  [ -f "$pr_fake/checks.n" ] || { echo "FAIL: (73) the run never reached the checks wait"; fails=1; }
  _pr_nothing 73 "$main73" "$origin73"

  rm -rf "$t"
  trap - EXIT
  [ "$fails" = 0 ] && echo ok
  exit "$fails"
fi

# ============================== argument parsing ==============================
repo="" worktree="" branch="" base="main" checked_sha="" test_cmd="" message="" wait_timeout=300 preflight_only="" test_cmd_given="" message_given=""
allow_paths=()
via_flag="" hold_id="" pr_summary="" pr_timeout="${SM_PR_TIMEOUT:-1800}" pr_poll="${SM_PR_POLL_INTERVAL:-20}" pr_method="${SM_PR_MERGE_METHOD:-merge}" audit_followup="${SM_MERGE_VIA_PR_AUDIT:-0}"
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; repo="$2"; shift 2;;
    --worktree) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; worktree="$2"; shift 2;;
    --branch) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; branch="$2"; shift 2;;
    --base) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; base="$2"; shift 2;;
    --checked-sha) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; checked_sha="$2"; shift 2;;
    --test) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; test_cmd="$2"; test_cmd_given=1; shift 2;;
    --allow) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; allow_paths+=("$2"); shift 2;;
    --message) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; message="$2"; message_given=1; shift 2;;
    --wait-timeout) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; wait_timeout="$2"; shift 2;;
    --preflight-only) preflight_only=1; shift;;
    --via-pr) [ "$via_flag" != 0 ] || { echo "--via-pr and --direct are mutually exclusive" >&2; exit 2; }; via_flag=1; shift;;
    --direct) [ "$via_flag" != 1 ] || { echo "--via-pr and --direct are mutually exclusive" >&2; exit 2; }; via_flag=0; shift;;
    --hold-id) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; hold_id="$2"; shift 2;;
    --summary) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; pr_summary="$2"; shift 2;;
    --pr-timeout) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; pr_timeout="$2"; shift 2;;
    --audit-followup) audit_followup=1; shift;;
    --selfcheck) shift;; # already handled above when it's $1; keep parser tolerant if it appears later
    -h|--help) _usage; exit 2;;
    *) echo "unknown arg: $1" >&2; _usage; exit 2;;
  esac
done

case "${SM_TEAM_MODE:-}" in 0|1|'') ;; *) echo "invalid SM_TEAM_MODE: $SM_TEAM_MODE (want 1 or 0)" >&2; exit 2;; esac
[ -n "$repo" ] || { echo "need --repo PATH" >&2; _usage; exit 2; }
[ -n "$worktree" ] || { echo "need --worktree PATH" >&2; _usage; exit 2; }
[ -n "$branch" ] || { echo "need --branch NAME" >&2; _usage; exit 2; }
[ -n "$checked_sha" ] || { echo "need --checked-sha SHA" >&2; _usage; exit 2; }
case "$wait_timeout" in ''|*[!0-9]*) echo "invalid --wait-timeout: $wait_timeout (want a non-negative integer)" >&2; exit 2;; esac

# --preflight-only has its own dedicated execution path and cannot be combined with other options.
# Checked via *_given (whether the flag was explicitly passed), not by testing the value for
# emptiness -- an earlier revision used "[ -n "$test_cmd" ]", which silently let
# "--preflight-only --message ''" (or --test '') through: the flag WAS combined, just with an
# empty value, which is still combining it per the stated contract.
if [ "$preflight_only" = "1" ]; then
  if [ "$test_cmd_given" = "1" ] || [ "$message_given" = "1" ]; then
    echo "--preflight-only is read-only and cannot be combined with --test or --message" >&2
    _usage
    exit 2
  fi
fi

# Closes a real command-injection concern: reject anything that isn't a plain branch-name charset
# before it ever reaches an unquoted-adjacent git invocation.
case "$branch" in
  *[!a-zA-Z0-9_/-]*) echo "invalid --branch: $branch (allowed charset: [a-zA-Z0-9_/-])" >&2; exit 2;;
  '') echo "invalid --branch: empty" >&2; exit 2;;
esac

[ -d "$repo" ] || { echo "--repo $repo is not a directory" >&2; exit 2; }
git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1 || { echo "--repo $repo is not a git working tree" >&2; exit 2; }
[ -d "$worktree" ] || { echo "--worktree $worktree is not a directory" >&2; exit 2; }
git -C "$worktree" rev-parse --is-inside-work-tree >/dev/null 2>&1 || { echo "--worktree $worktree is not a git working tree" >&2; exit 2; }

# --worktree must be an ACTUAL linked worktree of --repo (sharing the same git-common-dir, i.e. the
# same underlying object database via `git worktree add`), not merely a separate, independent clone of
# the same repository. Commit SHAs are portable across clones, so an independent clone could pass
# verify-gate.sh's own --checked-sha check while resolving --base entirely within its own, possibly
# STALE, local refs -- verify-gate.sh would correctly report a clean pass relative to that clone's own
# (stale) view, while the actual merge lands into --repo's real, newer state, silently bypassing the
# whole 'review is fresh relative to what actually gets merged' guarantee. git-common-dir is the one
# thing that's true for every genuine linked worktree and false for an independent clone.
repo_common_dir="$(cd "$repo" 2>/dev/null && cd "$(git rev-parse --git-common-dir)" 2>/dev/null && pwd -P)"
worktree_common_dir="$(cd "$worktree" 2>/dev/null && cd "$(git rev-parse --git-common-dir)" 2>/dev/null && pwd -P)"
if [ -z "$repo_common_dir" ] || [ -z "$worktree_common_dir" ] || [ "$repo_common_dir" != "$worktree_common_dir" ]; then
  echo "--worktree $worktree is not a linked worktree of --repo $repo (git-common-dir mismatch: repo='${repo_common_dir:-<unresolvable>}' worktree='${worktree_common_dir:-<unresolvable>}') -- refusing. --worktree must be created via 'git worktree add' against this exact --repo, not an independent clone (an independent clone can pass verify-gate.sh's own checks against its own, possibly stale, local refs while the actual merge lands somewhere entirely different)." >&2
  exit 2
fi

# The actual merge/push happens in $repo, so $repo must actually have $base checked out --
# otherwise the merge would silently land on whatever branch $repo happens to be on.
repo_branch="$(git -C "$repo" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "")"
if [ "$repo_branch" != "$base" ]; then
  echo "--repo $repo is checked out on '$repo_branch', not --base '$base' -- refusing (merge would land on the wrong branch)" >&2
  exit 2
fi

[ -n "$message" ] || message="Merge $branch"

# PR mode switch: --direct > --via-pr > SM_MERGE_VIA_PR (1|0) > per-repo `git config --bool secondmate.mergeViaPr`.
# With none of them set, via_pr stays 0 and everything below is the legacy direct push, unchanged.
via_pr=0
if [ -n "$via_flag" ]; then
  via_pr="$via_flag"
elif [ -n "${SM_MERGE_VIA_PR:-}" ]; then
  case "$SM_MERGE_VIA_PR" in 1) via_pr=1;; 0) via_pr=0;; *) echo "invalid SM_MERGE_VIA_PR: $SM_MERGE_VIA_PR (want 1 or 0)" >&2; exit 2;; esac
else
  via_cfg="$(git -C "$repo" config --bool --get secondmate.mergeViaPr 2>/dev/null)"; via_rc=$?
  if [ "$via_rc" -ge 2 ]; then echo "invalid git config secondmate.mergeViaPr (want true/false)" >&2; exit 2; fi
  [ "$via_cfg" != true ] || via_pr=1
fi
case "$audit_followup" in 1|0) ;; *) echo "invalid SM_MERGE_VIA_PR_AUDIT: $audit_followup (want 1 or 0)" >&2; exit 2;; esac

# ============================== preflight-only path (no working-tree/branch-ref/lock/ledger side effects -- fetch/merge-tree's own ordinary git-internal footprint is out of scope of that guarantee, see header comment above) ==============================
if [ "$preflight_only" = "1" ]; then
  # Same invariant the normal merge path enforces (see the identical check later in this file,
  # around the "Bug A fix" comment) -- --branch is the thing a merge would actually act on, so it
  # must resolve to EXACTLY --checked-sha. Without this, a caller could pass a STALE --checked-sha
  # (an old review) alongside a --branch that has since moved forward with new, unreviewed commits
  # -- preflight would check the old, reviewed SHA for conflicts and report "clean" while saying
  # nothing about the branch's actual current tip. Checked here too (not just relied upon at merge
  # time) because --preflight-only is read-only-by-design and never reaches that later check at all.
  branch_sha="$(git -C "$repo" rev-parse --verify "${branch}^{commit}" 2>/dev/null || echo "")"
  if [ -z "$branch_sha" ] || [ "$branch_sha" != "$checked_sha" ]; then
    echo "ERROR: --branch '$branch' resolves to '${branch_sha:-<does not resolve>}', which does not match --checked-sha '$checked_sha' -- --preflight-only cannot check a SHA that isn't --branch's own current tip." >&2
    exit 7
  fi
  # Validate git supports --write-tree (git merge-tree requires it)
  git merge-tree --help >/dev/null 2>&1 || { echo "UNSUPPORTED: git merge-tree --write-tree is not supported (requires git >= 2.38)" >&2; exit 7; }
  # Fetch origin to get current state of --base. NOTE: like any 'git fetch', this writes
  # .git/FETCH_HEAD, updates refs/remotes/origin/$base, and downloads any new objects into $repo's
  # object database -- the ordinary footprint of fetch itself, not something this script adds on
  # top. It does not touch $repo's working tree, index, HEAD/branch refs, lock, or ledger, and
  # every exit path below (clean, conflict, or unsupported) is otherwise identical to a real
  # read-only check of those five things. A caller that needs a fetch with literally zero writes
  # of any kind should use 'git ls-remote' up front themselves and pass its own base.
  if ! git -C "$repo" fetch origin "+refs/heads/$base:refs/remotes/origin/$base" >/dev/null 2>&1; then
    echo "ERROR: failed to fetch origin/$base (check network/permissions)" >&2
    exit 7
  fi
  # Get the current SHA of origin/<base> (the actual current state)
  origin_base_sha="$(git -C "$repo" rev-parse --verify "origin/$base^{commit}" 2>/dev/null || echo "")"
  if [ -z "$origin_base_sha" ]; then
    echo "ERROR: origin/$base does not resolve to a commit (fetch may be stale or branch doesn't exist)" >&2
    exit 7
  fi
  # Run git merge-tree --write-tree to check for conflicts
  # Exit 0 = clean, exit 1 = conflict, exit other = unsupported/error
  set +e
  merged_tree_sha="$(git -C "$repo" merge-tree --write-tree "$origin_base_sha" "$checked_sha" 2>&1)"
  merge_tree_rc=$?
  set -e
  if [ "$merge_tree_rc" -ne 0 ]; then
    if [ "$merge_tree_rc" -eq 1 ]; then
      # Conflict detected
      echo "CONFLICT: --preflight-only detected merge conflict between origin/$base ($origin_base_sha) and --branch '$branch' ($checked_sha)." >&2
      echo "ACTION: The maker must merge origin/$base INTO the branch itself (never rebase), then re-run checker+verify-gate, then re-issue the hold bound to the new SHA. bin/hold.py's existing --sha mismatch rejection already enforces this rebinding." >&2
      exit 6
    else
      # Non-1 exit code = unsupported or other error
      echo "UNSUPPORTED: git merge-tree --write-tree failed with exit code $merge_tree_rc (git may not support --write-tree)" >&2
      exit 7
    fi
  fi
  # Clean path: exit 8 with informational message
  echo "PREFLIGHT OK: --preflight-only confirms no merge conflict (clean merge)." >&2
  exit 8
fi

# Team mode (SM_TEAM_MODE=1): the PR path and the GitHub merge queue are mandatory; direct pushes are never allowed.
merge_queue=0
case "${SM_MERGE_QUEUE:-}" in 1) merge_queue=1;; 0|'') ;; *) echo "invalid SM_MERGE_QUEUE: $SM_MERGE_QUEUE (want 1 or 0)" >&2; exit 2;; esac
if [ "${SM_TEAM_MODE:-}" = 1 ]; then
  [ "$via_pr" = 1 ] || { echo "REFUSE: SM_TEAM_MODE=1 requires --via-pr (direct push is never allowed in team mode) -- nothing was touched." >&2; exit 2; }
  [ "${SM_MERGE_QUEUE:-}" != 0 ] || { echo "REFUSE: SM_TEAM_MODE=1 requires the merge queue; SM_MERGE_QUEUE=0 is refused -- nothing was touched." >&2; exit 2; }
  [ "$audit_followup" != 1 ] || { echo "REFUSE: team audit followups need their own reviewed SHA and human hold; --audit-followup is legacy-only." >&2; exit 2; }
  if [ "${#allow_paths[@]}" -eq 0 ] && [ -z "${SM_ALLOWED_PATHS:-}" ]; then
    echo "REFUSE: team mode requires declared scope (--allow PATH_OR_GLOB, repeatable, or SM_ALLOWED_PATHS)." >&2; exit 2
  fi
  merge_queue=1
fi
[ "$merge_queue" != 1 ] || [ "$via_pr" = 1 ] || { echo "REFUSE: SM_MERGE_QUEUE=1 applies to the PR path only; add --via-pr -- nothing was touched." >&2; exit 2; }

[ "$via_pr" != 1 ] || _pr_precheck   # exit 2 before ANY side effect (no lock, no ledger line)

# Anchored to $repo by default -- see header comment. Two callers pointing at the SAME --repo (however
# each one spells that path, and regardless of each one's own ambient CWD) resolve to the SAME lock and
# ledger, because mkdir/open operate on the OS-resolved location, not the literal string.
LOCK_DIR="${SM_LOOP_STATE:-$repo/.secondmate}/merge-sequencer.lock"
LEDGER="${SM_MERGE_LEDGER:-$repo/audit/merge-ledger.jsonl}"

# ============================== acquire lock ==============================
if ! _acquire_lock "$wait_timeout"; then
  # Best-effort, informational only -- no attempt was ever made, so this may be stale.
  pre_merge_base_sha="$(git -C "$repo" rev-parse --verify "${base}^{commit}" 2>/dev/null || echo "")"
  echo "ERROR: failed to acquire merge-sequencer lock ($LOCK_DIR) within ${wait_timeout}s -- another merge is in progress, or the lock is stuck. This is never auto-stolen; a human should investigate and remove it manually if stuck." >&2
  _append_ledger_or_warn LOCK_TIMEOUT ""
  exit 5
fi

# ============================== inside the lock: fresh gate, then merge, then push ==============================
if [ "$via_pr" = 1 ]; then
  # PR mode: temp dir for the throwaway worktree/body file (removed by _release_lock on every exit path), then the
  # owner requirement "merge needs an answered hold bound to the exact checked sha" -- before ANY mutation.
  if ! PR_TMP="$(mktemp -d "${TMPDIR:-/tmp}/sm-pr.XXXXXX")"; then
    PR_TMP=""; _release_lock; echo "ERROR: could not create a temp dir for PR mode" >&2; exit 2
  fi
  if ! _pr_check_hold; then
    hold_why="$(sed -n 1p "$PR_TMP/err" 2>/dev/null | cut -c1-200)"
    _release_lock
    echo "REFUSE: hold '$hold_id' does not authorize merging $checked_sha ($hold_why) -- an ANSWERED hold bound to this exact sha is required in PR mode." >&2
    _append_ledger_or_warn HOLD_MISMATCH ""
    exit 1
  fi
fi
# Freshly resolved right now, inside the lock, immediately before gating -- this (plus verify-gate.sh's
# own fresh rev-parse of $base) is the entire "re-verify right before merging" guarantee.
pre_merge_base_sha="$(git -C "$worktree" rev-parse --verify "${base}^{commit}" 2>/dev/null || echo "")"

# Ledger-only dirt is committed HERE (inside the lock, before the long gate) -- see header. Same exact-path
# exclusions as the authoritative dirty check below. Mixed dirt (exit 1) commits nothing and says nothing here
# (the check below reports it); any other failure only warns, the check below still decides.
ledger_ex=()
_x="$(_repo_relative_path "$repo" "$LOCK_DIR")"; [ -n "$_x" ] && ledger_ex+=(--exclude "$_x")
ledger_excl="$(_merge_ledger_exclusion)"   # shared with the authoritative check below so the two cannot diverge
[ -n "$ledger_excl" ] && ledger_ex+=(--exclude "$ledger_excl" --exclude "$ledger_excl.lock")
if [ "${SM_STRICT_CLEAN:-}" != "1" ]; then
  ledger_task="${branch#sm/}"
  ledger_n="$("$LEDGER_LOCK" retry-count --repo "$repo" --task "$ledger_task" 2>/dev/null)" || ledger_n=0
  ledger_msg="audit: ledgers right before $ledger_task merge"
  [ "${ledger_n:-0}" -gt 0 ] 2>/dev/null && ledger_msg="$ledger_msg (retry $ledger_n)"
  ledger_rc=0
  ledger_sha="$("$LEDGER_LOCK" commit --repo "$repo" --message "$ledger_msg" "${ledger_ex[@]+"${ledger_ex[@]}"}")" || ledger_rc=$?
  case "$ledger_rc" in
    0) [ -n "$ledger_sha" ] && echo "NOTE: committed ledger-only dirt in $repo as $ledger_sha ('$ledger_msg')" >&2 ;;
    1) ;;
    *) echo "WARNING: could not commit the ledger-only dirt in $repo (bin/ledger-lock.py commit exit $ledger_rc) -- continuing; the dirty check below decides." >&2 ;;
  esac
fi

gate_cmd=(bash "$VERIFY_GATE" --worktree "$worktree" --base "$base" --checked-sha "$checked_sha")
for allowed in ${allow_paths[@]+"${allow_paths[@]}"}; do gate_cmd+=(--allow "$allowed"); done
[ -n "$test_cmd" ] && gate_cmd+=(--test "$test_cmd")
gate_output="$("${gate_cmd[@]}" 2>&1)"
gate_rc=$?

if [ "$gate_rc" -ne 0 ]; then
  _release_lock
  printf '%s\n' "$gate_output" >&2
  _append_ledger_or_warn GATE_REFUSE ""
  exit 1
fi

# Bug A fix: verify-gate.sh only confirms --worktree's own HEAD matches --checked-sha -- it has no
# opinion on --branch at all. Without this check, --branch could be ANY string (a completely different,
# never-reviewed branch) and this script would happily merge that instead of the reviewed commit.
# --branch is the thing actually merged, so it must resolve to EXACTLY the reviewed commit.
branch_sha="$(git -C "$repo" rev-parse --verify "${branch}^{commit}" 2>/dev/null || echo "")"
if [ -z "$branch_sha" ] || [ "$branch_sha" != "$checked_sha" ]; then
  _release_lock
  echo "REFUSE: --branch '$branch' resolves to '${branch_sha:-<does not resolve>}', which does not match --checked-sha '$checked_sha' (the commit verify-gate.sh actually reviewed in --worktree '$worktree'). Refusing to merge a branch that was never verified as this exact commit." >&2
  _append_ledger_or_warn BRANCH_MISMATCH ""
  exit 1
fi

# Bug B fix: a bare 'git merge' failing does NOT always mean THIS invocation created a fresh
# conflict -- $repo may already have an unrelated, in-progress conflicted merge (e.g. a human's own
# unresolved conflict resolution) sitting there from before this invocation ever started. If so, git
# itself will refuse to even start our merge, and treating that identically to a fresh conflict would
# make us call `git merge --abort`, DESTROYING a conflict state that was never ours to touch. Detect
# and refuse BEFORE attempting our own merge -- never call --abort on a merge we didn't start.
if git -C "$repo" rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1; then
  _release_lock
  echo "ERROR: $repo already has an in-progress merge (MERGE_HEAD present) that this invocation did not start -- refusing to touch it. A human must resolve or abort it directly in $repo before this can retry." >&2
  exit 2
fi
repo_dirty="$(
  lock_excl="$(_repo_relative_path "$repo" "$LOCK_DIR")"
  excl_args=()
  [ -n "$lock_excl" ] && excl_args+=(":(exclude,literal)$lock_excl")
  [ -n "$ledger_excl" ] && excl_args+=(":(exclude,literal)$ledger_excl")
  # the ledger file writer-lock sibling (bin/ledger-lock.py append) is the same kind of self-created artifact
  [ -n "$ledger_excl" ] && excl_args+=(":(exclude,literal)$ledger_excl.lock")
  git -C "$repo" status --porcelain -- . "${excl_args[@]+"${excl_args[@]}"}" 2>/dev/null
)"
if [ -n "$repo_dirty" ] && [ "${SM_STRICT_CLEAN:-}" != "1" ]; then
  # Ledger-only dirt that appeared DURING the gate: tolerated, NOT committed/stashed/discarded.
  if ledger_dirt="$("$LEDGER_LOCK" dirt --repo "$repo" "${ledger_ex[@]+"${ledger_ex[@]}"}" 2>/dev/null)"; then
    ledger_dirt_paths="$(printf '%s\n' "$ledger_dirt" | sed -n 's/^LEDGER //p' | grep -v '\.lock$' | tr '\n' ' ')"
    [ -z "$ledger_dirt_paths" ] || echo "NOTE: ledger-only changes in $repo (appeared during the gate) are not included in this merge and stay uncommitted; they will be committed by the next merge or by hand: $ledger_dirt_paths" >&2
    repo_dirty=""
  fi
fi
if [ -n "$repo_dirty" ]; then
  _release_lock
  echo "ERROR: $repo is not in a clean, mergeable state (uncommitted changes present that this invocation did not create) -- refusing to touch it. A human must investigate $repo directly before this can retry." >&2
  printf '%s\n' "$repo_dirty" >&2
  exit 2
fi

# Advisory-only echo, printed right before the real merge (never on --preflight-only, which returns
# above and never reaches here). Cannot verify plugin.json/README/REFERENCE/ARCHITECTURE were actually updated --
# that would be a much bigger feature -- this only reminds whoever is about to merge, per CLAUDE.md's
# own standing pre-push requirement (a real, recurring miss logged more than once, searchable via
# `bin/audit-log.py search` over audit/decision/).
echo "REMINDER: before this merge lands, confirm .claude-plugin/plugin.json's version was bumped and README.md, docs/REFERENCE.md, and docs/ARCHITECTURE.md are synced with this change (CLAUDE.md's pre-push requirement)." >&2

[ "$via_pr" != 1 ] || _pr_main   # never returns

merge_output="$(git -C "$repo" merge --no-ff "$branch" -m "$message" 2>&1)"
merge_rc=$?
if [ "$merge_rc" -ne 0 ]; then
  # A failed 'git merge' does NOT always mean a genuine content conflict -- it can also fail for reasons
  # that never even attempt a real three-way merge, most commonly a repo-configured 'pre-merge-commit'
  # hook rejecting the merge by policy (sign-off requirements, commit-message linting, etc; a real,
  # legitimate mechanism). 'git ls-files -u' listing unmerged paths is the ground truth for whether an
  # actual content conflict occurred; if it's empty, git refused before ever writing conflicted index
  # state, and this must be classified differently so a human/dispatcher reading the ledger reaches for
  # the right remediation (fix the policy issue, not resolve a conflict that never existed).
  unmerged_paths="$(git -C "$repo" ls-files -u 2>/dev/null)"
  git -C "$repo" merge --abort >/dev/null 2>&1 || true
  _release_lock
  if [ -n "$unmerged_paths" ]; then
    echo "MERGE CONFLICT merging '$branch' into '$base' in $repo (aborted, $repo left unchanged):" >&2
    printf '%s\n' "$merge_output" >&2
    _append_ledger_or_warn MERGE_CONFLICT ""
  else
    echo "MERGE REJECTED merging '$branch' into '$base' in $repo -- git refused before any real content conflict occurred (no unmerged paths; likely a pre-merge-commit hook or similar policy check). Aborted, $repo left unchanged. git's own output:" >&2
    printf '%s\n' "$merge_output" >&2
    _append_ledger_or_warn MERGE_REJECTED ""
  fi
  exit 3
fi

merged_sha="$(git -C "$repo" rev-parse HEAD)"

# Sampled BEFORE the first push attempt, and monotonically re-sampled (OR'd, never reset back to
# 0) before every retry -- see the retry loop below. A pre-push hook can delete itself, or chmod
# itself non-executable, as its OWN last action right before exiting nonzero (verified via a
# direct, real reproduction: an executable hook that removes itself is genuinely gone from disk by
# the time anything checks for it afterward), and can ALSO be installed only partway through a
# (potentially long) recovery fetch/merge, before a LATER retry's own push (also verified directly)
# -- sampling once at the very top misses the second case; re-checking fresh on every retry (naive
# overwrite, not OR) would have reopened the first. Monotonic accumulation closes both: once any
# sample sees a hook, the flag stays 1 for the rest of this invocation regardless of what a later
# sample (after the hook may have already run and cleaned up) would see on its own.
had_pre_push_hook=0
_repo_has_pre_push_hook() {
  local hooks_dir
  hooks_dir="$(git -C "$repo" rev-parse --git-path hooks 2>/dev/null)" || return 1
  case "$hooks_dir" in
    /*) : ;;
    *) hooks_dir="$repo/$hooks_dir" ;;
  esac
  [ -x "$hooks_dir/pre-push" ]
}
_repo_has_pre_push_hook && had_pre_push_hook=1

# P1: bounded push-race recovery with exact race-signature regex matching
# Run push with LC_ALL=C to ensure English-language stderr for regex matching
push_output=$(LC_ALL=C git -C "$repo" push origin "$base" 2>&1)
push_rc=$?
if [ "$push_rc" -ne 0 ]; then
  # Classify the failure using bash's own '=~' (no subprocess, no pipe -- 'echo ... | grep -q'
  # lets grep exit the instant it matches, which can SIGPIPE-kill the left-hand producer under
  # 'set -o pipefail' (line 44) for a large enough push_output, e.g. a verbose hook dumping lots of
  # diagnostic text before its actual rejection line -- this would silently misreport a real
  # PUSH_FAILED/hook rejection as an unrelated failure. '=~' has no producer process to kill.
  #
  # REF-LOCK RACE CHECK RUNS FIRST, WITH ABSOLUTE PRIORITY over the hook check. A genuine
  # CONCURRENT server-side ref-transaction race (two pushes landing on the receiving end at
  # nearly the same instant) is ALSO relayed with "remote: "/"[remote rejected]" framing --
  # verified empirically with two real concurrent pushes against a bare repo -- so the hook
  # check below cannot be trusted to run first here.
  #
  # Matches ONLY the "(incorrect old value provided)" parenthetical reason, and ONLY when it
  # appears on a line that is NOT itself a relayed "remote: <text>" line. An earlier revision
  # matched the literal words "cannot lock ref" anywhere in the raw output (fooled by a hook
  # message containing that exact phrase as ordinary policy English); the NEXT revision narrowed
  # to the "(incorrect old value provided)" parenthetical but still searched the whole raw blob,
  # which a SERVER-SIDE hook can ALSO spoof by printing that exact string itself -- verified
  # empirically: a server-side hook's own attempt to print "(incorrect old value provided)" (or
  # even a full fake "! [remote rejected] ... (incorrect old value provided)" line) still gets
  # git's normal "remote: " relay prefix, and git's REAL client-generated summary line (never
  # "remote: "-prefixed) appears as a SEPARATE line alongside it. Filtering out every
  # "remote: "-prefixed line closes THAT class -- but a LOCAL 'pre-push' hook runs entirely
  # client-side, BEFORE git ever attempts the network-level push at all, so its stderr has no
  # "remote: " relay prefix (or ANY other distinguishing marker) whatsoever: verified empirically
  # that its output is indistinguishable in shape from git's own client-generated text. Since
  # 'pre-push' rejecting means the push never reached the server (the genuine ref-CAS failure this
  # check exists to recognize is architecturally impossible to also have occurred in that same
  # invocation), the correct fix is a filesystem-level check, not another text pattern: if $repo
  # had (or ever has) an executable pre-push hook installed (respecting core.hooksPath) -- sampled
  # into $had_pre_push_hook before the first push AND monotonically re-sampled (OR'd, never reset)
  # before every retry, so a hook that existed at ANY sample point stays remembered even after it
  # deletes/chmod's itself as its own last action -- never trust ANY text match here; fall through
  # to the hook-rejection/plain-race checks below instead, which report PUSH_FAILED rather than
  # misclassifying.
  _client_lines_only() {
    local out="" line
    while IFS= read -r line || [ -n "$line" ]; do
      case "$line" in
        "remote: "*) ;;  # hook/server relay -- never trust this line's content structurally
        *) out+="$line"$'\n';;
      esac
    done <<< "$1"
    printf '%s' "$out"
  }
  _is_ref_lock_race() {
    [ "$had_pre_push_hook" = 1 ] && return 1
    local client_only
    client_only="$(_client_lines_only "$1")"
    case "$client_only" in
      *"(incorrect old value provided)"*) return 0;;
    esac
    return 1
  }
  # HOOK CHECK RUNS SECOND, WITH PRIORITY over the plain race-keyword check (but never over the
  # ref-lock race above) -- not merely "excluded from" the race regex. A hook/protected-branch
  # rejection message is admin-authored, arbitrary text, and can legitimately contain race-shaped
  # words (e.g. "rejected because branch is behind policy") -- classifying by race-keyword-presence
  # alone would retry a permanent policy rejection forever, hiding the real failure. Git's own
  # rejection framing is a much more reliable, non-keyword discriminator: ANY server-side rejection
  # (a real remote hook, or a local bare-repo pre-receive hook used by this file's own selfcheck
  # fixtures) is relayed to the client with a literal "remote: " line prefix and shows "[remote
  # rejected]" in the summary line -- wording git itself controls, not something a hook author can
  # spoof through their own message text. A genuine local, client-side non-fast-forward rejection
  # (the only thing recovery should ever retry via THIS check) has neither: plain "[rejected]" with
  # no "remote" inside the brackets, and no "remote: " lines at all (verified empirically: a real
  # hook rejection vs. a real fast-forward race produce exactly this observable difference on this
  # git version).
  _is_hook_rejection() {
    case "$1" in
      *"remote: "*|*"[remote rejected]"*) return 0;;
    esac
    local re='(pre-receive|pre-update|updatehook|hook rejection|protected branch)'
    local rc
    shopt -s nocasematch
    [[ "$1" =~ $re ]]; rc=$?
    shopt -u nocasematch
    return "$rc"
  }
  # SAME '$had_pre_push_hook' guard as '_is_ref_lock_race' above, for the SAME reason via a
  # DIFFERENT sibling path: a LOCAL 'pre-push' hook's arbitrary message can ALSO coincidentally
  # contain one of the plain race keywords below (e.g. "your branch appears behind our compliance
  # baseline") -- verified empirically. But a pre-push hook is not the only source of arbitrary
  # LOCAL text a push can produce: a transport helper, proxy wrapper, or credential helper can ALSO
  # write to stderr, and a bare keyword match anywhere in the blob (e.g. a fabricated "fatal:
  # transport backend is behind on maintenance") was misclassified as a race the exact same way,
  # with no installable hook file to check for at all. The fix generalizes the same way
  # _is_ref_lock_race's own fix did: git's REAL client-side non-fast-forward rejection is always
  # framed as a "! [rejected] <src> -> <dst> (<reason>)" structural summary line -- verified
  # empirically for "fetch first" (and, by the same client code path, for every other reason in the
  # keyword list below) -- which arbitrary external text has no reason to replicate. Requiring
  # "[rejected]" (the bare, non-"remote"-prefixed form -- "[remote rejected]" is a DIFFERENT,
  # server-side marker already handled by _is_hook_rejection/_is_ref_lock_race above) alongside the
  # keyword closes this the same structural way, not with another enumerated exclusion.
  _is_race() {
    [ "$had_pre_push_hook" = 1 ] && return 1
    case "$1" in
      *"[rejected]"*) : ;;
      *) return 1 ;;
    esac
    local re='(behind|fast[- ]?forward|stale info|fetch first|contains work that you do not have)'
    local rc
    shopt -s nocasematch
    [[ "$1" =~ $re ]]; rc=$?
    shopt -u nocasematch
    return "$rc"
  }

  if _is_ref_lock_race "$push_output" || { ! _is_hook_rejection "$push_output" && _is_race "$push_output"; }; then
    # Genuine race detected! Attempt bounded recovery. The initial push above already counts as
    # attempt 1 of 3 total -- the loop below performs attempts 2 and 3 (2 more real push calls),
    # never a 4th.
    echo "PUSH RACE (attempt 1/3): push failed, attempting race recovery..." >&2

    # The lock stays held through the ENTIRE recovery sequence below (fetch, merge, retry-push,
    # every attempt) -- same as the normal merge+push path already holds it through both. An
    # earlier revision released the lock at the top of each retry iteration, on the theory of not
    # blocking other waiters during network I/O -- but $repo's WORKING TREE/INDEX/HEAD is what the
    # lock actually protects, and recovery's own 'git merge' mutates exactly that, still inside
    # $repo, for the full duration of every retry attempt. Releasing it there let a second,
    # concurrent invocation targeting the SAME --repo acquire the lock and merge/push into that
    # same checkout WHILE this invocation's recovery was still in progress -- reproduced directly
    # with two real concurrent invocations: the second completed successfully mid-recovery of the
    # first, defeating the entire "serialize concurrent merges to the same primary checkout"
    # purpose this script exists for. Every _release_lock call elsewhere in this file is
    # immediately followed by exit; this loop's own exits (below) are no different.
    for attempt in 2 3; do
      echo "PUSH RACE (attempt $attempt/3): push failed, attempting race recovery..." >&2

      # git fetch origin (only touches remote-tracking refs, never working tree)
      if ! git -C "$repo" fetch origin >/dev/null 2>&1; then
        echo "PUSH RACE EXHAUSTED: failed to fetch origin before attempt $attempt" >&2
        _append_ledger_or_warn PUSH_RACE_EXHAUSTED ""
        exit 4
      fi

      # git merge origin/<base> INTO $repo (SECOND merge, separate from the one that already landed)
      # Give this recovery merge commit a distinctive message
      recovery_msg="merge-sequencer: race recovery (attempt $attempt/3)"
      # --no-ff: without it, a merge that would otherwise fast-forward (or find nothing new at all,
      # e.g. in a test fixture that fakes a push failure without origin actually advancing) creates
      # NO commit at all, silently defeating the point of the distinctive per-attempt message --
      # the whole reason this recovery is auditable via git log alone, not just the ledger.
      merge_recovery_out=$(git -C "$repo" merge --no-ff "origin/$base" -m "$recovery_msg" 2>&1)
      merge_recovery_rc=$?
      if [ "$merge_recovery_rc" -ne 0 ]; then
        # Recovery merge itself conflicted!
        git -C "$repo" merge --abort >/dev/null 2>&1 || true
        echo "PUSH RACE EXHAUSTED: recovery merge conflicted on attempt $attempt" >&2
        echo "NOTE: the local merge commit $merged_sha for '$branch' is still present on '$base' in $repo" >&2
        _append_ledger_or_warn PUSH_RACE_EXHAUSTED ""
        exit 4
      fi

      # Re-sample immediately before EACH retry push, OR'd into the flag (never reset back to 0).
      # Round 8 closed "a hook exists at the start, then deletes itself" by sampling once before
      # attempt 1 and never re-checking. Round 9/10 found the OTHER direction this single sample
      # misses: a hook installed DURING the (potentially long, real-world) recovery fetch/merge
      # window, before attempt 2 or 3's own push, was invisible to a check that only ever ran once
      # at the very top. Monotonic OR closes both without reopening either: once a hook is SEEN at
      # any sample point, the flag stays 1 for the rest of this invocation regardless of whether a
      # LATER sample (after the hook has done its own damage and possibly deleted itself) would
      # have missed it. A naive re-sample that overwrote the flag each time would have reintroduced
      # round 8's exact gap for attempts 2/3; this doesn't, because it only ever adds evidence.
      _repo_has_pre_push_hook && had_pre_push_hook=1
      # Retry push (this IS attempt $attempt -- the loop variable already counts it)
      push_output=$(LC_ALL=C git -C "$repo" push origin "$base" 2>&1)
      push_rc=$?
      if [ "$push_rc" -eq 0 ]; then
        # Recovery succeeded!
        final_merged_sha="$(git -C "$repo" rev-parse HEAD)"
        _append_ledger_or_warn PUSH_RACE_RECOVERED "$final_merged_sha"
        echo "merged $branch -> $base as $final_merged_sha (pushed to origin after race recovery)" >&2
        exit 0
      fi

      # This attempt failed too -- ESCALATE UNLESS the failure is STILL POSITIVELY CONFIRMED to be
      # the same kind of race, using the exact same classification as the initial push above. An
      # earlier revision of this check only escalated on a confirmed hook rejection and silently
      # continued retrying on anything else -- which meant a completely unrelated failure mid-loop
      # (an expired credential: "fatal: Authentication failed for origin", a transport/network
      # error, or anything else neither a race nor a recognized hook signature) fell through to
      # "keep retrying" by default, burning an attempt and ultimately reporting PUSH_RACE_EXHAUSTED
      # for a failure that was never a race at all. Fail closed instead: only continue the loop
      # when the failure is affirmatively still race-shaped.
      if _is_ref_lock_race "$push_output" || { ! _is_hook_rejection "$push_output" && _is_race "$push_output"; }; then
        continue  # still race-shaped -- proceed to the next attempt (or exhaust below)
      fi
      echo "PUSH RACE EXHAUSTED: recovery attempt $attempt/3 failed for a reason that is no longer race-shaped (hook/protected-branch rejection, or an unrelated failure such as auth/network)" >&2
      echo "NOTE: the local merge commit $merged_sha for '$branch' is still present on '$base' in $repo" >&2
      printf '%s\n' "$push_output" >&2
      _append_ledger_or_warn PUSH_RACE_EXHAUSTED ""
      exit 4
    done

    # All 3 attempts (1 initial + 2 retries) exhausted
    _release_lock
    echo "PUSH RACE EXHAUSTED: all 3 attempts failed" >&2
    echo "NOTE: the local merge commit $merged_sha for '$branch' already landed on '$base' in $repo -- it was NOT reverted" >&2
    _append_ledger_or_warn PUSH_RACE_EXHAUSTED ""
    exit 4
  else
    # Not a race (or a hook/protected-branch rejection, which always takes priority) -> PUSH_FAILED, no retry
    _release_lock
    echo "PUSH FAILED pushing '$base' to origin from $repo:" >&2
    printf '%s\n' "$push_output" >&2
    echo "NOTE: the local merge commit $merged_sha for '$branch' already landed on '$base' in $repo -- it was NOT reverted. Only the push to origin needs a manual retry, e.g.: git -C $repo push origin $base" >&2
    _append_ledger_or_warn PUSH_FAILED ""
    exit 4
  fi
fi

_append_ledger_or_warn SUCCESS "$merged_sha"
_release_lock
echo "merged $branch -> $base as $merged_sha (pushed to origin)"
exit 0
