# secondmate architecture

How secondmate turns a single coding agent into a maker/checker crew that ships only verified work.

## The problem it solves

A single agent that writes *and* judges its own code has one fatal flaw: its blind spots are correlated
with itself. The same model that made a mistake tends to miss it on review, and it will happily report
"done" on code it never really verified. secondmate is a structural answer to that: separate the hands that
build from the eyes that check, make the eyes a **different model**, and never let anything irreversible
happen without a real gate and a human.

Two principles run through every component:

- **Scripts own mechanics, agents own judgment.** Anything exact and repeatable (isolating a worktree,
  comparing a SHA, counting a loop, parsing a verdict) is deterministic bash/python, never left to an LLM.
  Anything that needs understanding (writing code, adjudicating a finding) is an agent. They never mix.
- **State lives on disk, not in a conversation.** Every decision, loop counter, and audit record is a file.
  Kill any session and the next one reconciles from disk. A restart is a non-event.

## Separate-clone team mode (opt-in)

The loop and detailed direct-push/PR mechanics below describe the legacy single-clone
workflow unless stated otherwise. `SM_TEAM_MODE=1` replaces its shared-aggregate and
integration assumptions; invalid values refuse before side effects. See
[`team-workflow.md`](team-workflow.md) for migration and owner-authorized rollout.

- GitHub, not a laptop lock, coordinates integration. Team mode requires PR mode,
  `SM_MERGE_QUEUE=1`, a remote **MERGE** queue and independently required application
  CI on `merge_group`'s combined `github.sha`. Code cannot provision these settings.
  An attestation may avoid duplicate model review, never candidate tests.
- The gate/sequencer require repeatable `--allow` or newline `SM_ALLOWED_PATHS`.
  Explicit flags override env; the gate checks authored changes from the common
  ancestor, excluding upstream-only files. Scope remains advisory, not a sandbox.
- `merge-queue.py discover` validates policy; `merge` enqueues the exact PR head and
  revalidates policy/state with bounded requests. Queue acceptance/timeout is not
  success: preserve the PR and task resources, inspect/resume rather than duplicate.
- Observed merge/head/base and fresh fetched ancestry must be proven before local
  completion. Expected-head remote deletion is conditional (a deletion lease, never
  a forced ref update). Query/deletion/synchronization errors remain unresolved.
- Merge records join other immutable `audit/events/<kind>/<id>.json` files. Historical
  aggregates and tracked INDEX/counters are frozen; generated views stay local.
  `ledger-lock.py verify-new-delta --repo R --base B --head H` validates new regular
  `100644 blob` additions, not merely paths. It permits immutable event files (matching
  JSON metadata required), plus new per-task flow/decision Markdown and review JSON
  artifacts (their contents are not validated by this exemption). Team aggregate appends and automatic legacy-ledger conflict resolution are refused.
- Team SUCCESS evidence-write failure exits 9 without completion or legacy fallback.
  Team `--audit-followup` is refused: a separate audit PR requires separate reviewed-SHA
  approval. Legacy `SM_HOLD_DELTA_EQUIVALENCE` is ignored in team mode: the human
  approval stays exact-SHA while candidate testing advances separately. No automatic
  hold answers, admin bypass or forced branch updates.
- Cleanup requires exact recorded ownership, strict history and explicit backend.
  `claim-ledger.py status --json` exposes full owner/scope without tokens; corrupt,
  conflicting, unreadable, invalid-UTF-8 or broken-symlink history is UNKNOWN, not empty.
  Team `close-out.sh` routes to `close-out-evidence.py`; malformed/unavailable Herdr
  ownership never permits destructive Git fallback. `teardown-check.sh` reports
  ABSENT (0), PRESENT (1), UNKNOWN/UNVERIFIED (3), never a clean result for a failed query.
- Shared Jira/GitHub owner/scope declarations coordinate people, not distributed
  locks. Lessons require task evidence and human adoption; local metrics remain
  caller-reported observations, not spending enforcement or authenticated identity.

## Roles

| Role | Who | Job | Constraint |
|---|---|---|---|
| **Captain** | you (human) | state intent, approve risky actions | the only merge authority |
| **Top-level supervisor** | Claude Code (Sonnet), human-facing | recognize the trigger, dispatch a fresh sub-agent-supervisor, watch for progress/staleness, relay stuck/hold situations verbatim, stay free for the next input | never runs the maker/checker/gate/hold/merge loop itself once the trigger fires |
| **Sub-agent-supervisor** | Claude Code (Sonnet), dispatched | plan, triage, orchestrate, adjudicate, integrate — the loop's stages 0-10 all run here | never writes project code itself |
| **Planners** | 6 open-weight models via pi | each covers one dimension of the task in parallel | headless, edit-locked (Read/Grep/Bash, no edit/write) |
| **Maker** | Claude or pi + GLM-5.3 | implement the change in an isolated worktree | works only in its own worktree |
| **Checker** | a *different* model (tier model) | review the diff adversarially | physically read-only, edit-locked |

The separation is the point: **maker is not checker, and they run different model families** so their
failure modes do not overlap. Planners are also a different family from both — genuine model diversity, not simulated.
The top-level supervisor is kept out of the workshop entirely: it dispatches, it does not build or adjudicate,
so its own attention scales across however many tasks it hands off. The dispatched sub-agent-supervisor is
where "never writes project code itself" actually applies — it commands the maker/checker/gate/hold/merge
loop for its one task, but never builds.

The model tier is chosen per dispatch at triage (`--tier`: `critical` / `normal` / `light`, default `normal`);
maker and checker are both resolved through `bin/models.py` from `SM_MODELS_CONFIG` (flag > env > tier
config), and the maker's ponytail level is `full` for loop rounds 1-2 and `ultra` from round 3.

## The loop

```mermaid
flowchart TD
    Cap([Captain]) -->|goal, trigger holds| SUP[Top-level supervisor: Claude Code + ponytail]
    SUP -->|dispatch: solo, or batch up to 10| SS[Sub-agent-supervisor: fresh dispatched context]
    SS --> PC[plan-committee.sh<br/>6 models in parallel]
    PC --> SYN[Sub-supervisor synthesizes<br/>consolidated plan]
    SYN --> ROUTE{Route maker}
    ROUTE -->|needs judgment / MCP| MKC[Claude maker]
    ROUTE -->|well-specified / pure code| MKQ[pi + GLM-5.3 maker]
    MKC --> TRI{Triage: ship or scout, full or fast}
    MKQ --> TRI
    TRI -->|reasoning one-shot| RS[reason.sh: different model, read-only]
    RS --> TRI
    TRI -->|spawn: herdr worktree create OR new-worktree.sh| WT[isolated worktree + pane]
    WT --> MK[Maker: implements]
    MK -. guarded by .-> GD[loop-guard.sh plus run-round.sh]
    MK -->|commit diff| PR[prune-output.sh: trim logs]
    PR --> CH[launch-checker.sh: tier model, edit-locked]
    CH --> EV[/verdict envelope JSON/]
    EV --> VD{verdict.py}
    VD -->|fail| S3[Sub-supervisor: synthesize fix plan]
    S3 --> MK
    VD -->|error or refused| STOP2([escalate / fix checker])
    VD -->|pass| GT{verify-gate.sh: clean, exact-SHA, tests}
    GT -->|refuse| MK
    GT -->|pass| HD{hold.py: sub-supervisor's OWN hold<br/>your approval}
    HD -->|merge| MS[merge-sequencer.sh:<br/>lock, re-gate fresh, merge, push<br/>or --via-pr: PR, CI, merge]
    HD -->|hold or abandon| STOP([stop])
    MS --> INT[integrate]
    INT --> TD[Teardown: close panes, worktree, branch]
    TD --> AU[Audit trail: audit-log.py add -> per-task file + INDEX.md]
    AU --> LF[Lesson feedback: tag injected lessons]
    LF -->|terminal tag| SUP
    SUP -->|dispatch-report.py exit code| Cap
```

## Stage by stage

Each stage exists to close a specific failure mode. Stages 0-10 below all run inside a **dispatched
sub-agent-supervisor's** own context, never the top-level, human-facing supervisor's — dispatch (solo for
one task, batched for up to 10 concurrent) is the one path once the trigger fires, not an alternative to
this loop. See "Primitives for dispatched sub-agent-supervisors" further down for the dispatch mechanics
themselves.

Right after claiming its task-id and before stage 0, the sub-agent-supervisor checks what default
Claude Code task-tracking tool is actually available in its own session (the single `TodoWrite`
tool, or the newer four-tool `TaskCreate`/`TaskGet`/`TaskUpdate`/`TaskList` set) and seeds a
self-reported checklist with whichever is present, falling back to an equivalent plain checklist
only if neither is available, mirroring the stages below and updating each item's status as it
actually progresses — a same-process tracking aid local to its own run, distinct from
`progress-ledger.py`'s cross-task checkpoint mechanism; see SKILL.md for the exact requirement.

0. **Plan Committee** *(scaled by task complexity: `--mode plan-of-3` for `standard`/`codemod`, `--mode full` for `critical`, skipped or `reason.sh`-assisted for `surgical`/`spike`/`audit-only`)*.
   For `standard` and `codemod` work, `plan-committee.sh --mode plan-of-3` spawns 3 orthogonal headless lenses in parallel (*Minimalist*, *Adversarial Security & Concurrency*, *Boundary/Zero-Overlap*), shuffles candidates blindly into `Candidate 1..3`, and runs a Judge synthesis emitting `hybrid_grafts`. For `critical` work, `--mode full` spawns 6 headless pi planners in parallel (resolved via `models.py resolve-slot --kind planner`, with a bounded `repo-map.py` codebase skeleton injected automatically),
   and the supervisor also runs `/adhd` as a Claude sub-agent for rapid cognitive-frame divergence.
   All outputs land in `.secondmate/planning/`. Each planner is invoked in pi JSON mode and its final assistant text is extracted with multipart-aware parsing; known tool-call token dialects, unexpected content parts, empty output, and non-`stop` completion are rejected. A rejected response is retried once with a deliberately changed prompt; a successful retry is visibly marked as self-healed, while a second bad response preserves its raw text and fails the aggregate command. The directory records its task and refuses a different task's non-empty prior output rather than overwriting it. The supervisor reads the accepted outputs, synthesizes a single
   consolidated plan (with ponytail active — speculative ideas get cut), and routes to the right maker.
   *Guards against:* a single model's blind spots dominating the plan; over-engineered implementations
   from a single perspective.

1. **Triage.** Classify the task `ship` (produces a diff) vs `scout` (report only), and a rigor tier `full`
   vs `fast`. If the answer needs hard reasoning with no tools (root-cause, plan review, pre-mortem), delegate
   a **reasoning one-shot** (`reason.sh`) on a reasoning model so the supervisor does not burn its own context.
   *Guards against:* heavyweight review on trivial edits; spending the expensive supervisor model on pure analysis.

2. **Spawn.** Two paths: `new-worktree.sh` (headless / not in herdr) or `herdr worktree create` (inside herdr)
   — creates a fresh git worktree on an `sm/<task>` branch. `herdr worktree create` additionally opens a
   dedicated herdr workspace/tab/pane; `.result.root_pane.pane_id` is used directly to start the pi maker
   agent, keeping it in its own workspace rather than the supervisor's.
   `new-worktree.sh` (and `herdr agent start --pane <root_pane_id>` for the Claude-maker path) also drops a maker marker — see
   **Scope guard** below.
   *In addition to marking, the supervisor must call `caffeinate-guard.sh start` after the worktree is created* to prevent system sleep during the session (8-hour ceiling via `-t` flag as defense-in-depth orphan cleanup). This is a no-op if already running, spawning a single long-lived guard process per session. Not marking the worktree with `mark-maker.sh` before starting the maker agent is a critical failure — scope-guard.py won't activate, letting the maker access the primary checkout. Not starting `caffeinate-guard.sh` lets the laptop sleep mid-session, leaving processes orphaned.
   *Guards against:* a maker corrupting the main tree; parallel makers colliding on one repo; unattended runs interrupted by macOS sleep.

3. **Implement (guarded).** The maker works, wrapped by two deterministic guards:
   - `run-round.sh` gives each invocation a **wall-clock timeout** and an **idle watchdog** (kills it if
     output stops growing), and writes a paired audit record **even if it is killed**, so no round ends as an
     orphaned start with no outcome.
   - `loop-guard.sh action` hashes each round's canonical action and **aborts a no-progress loop** (same action
     repeated N times, counting failed attempts too); `loop-guard.sh round` enforces a per-run round cap and a
     global spawn cap where exhaustion reports `budget-limited`, never "success".
     **Machine-parseable restart signal**: for `n >= 3` repeats (before `ABORT_REPEATS`), `loop-guard.sh action`
     prints `RESTART: identical action nx — kill this maker and restart fresh with the round-state handoff file.`
     and exits `5` to signal the supervisor to kill and restart the maker with fresh state
     (`SM_ROUND_STATE:-${SM_LOOP_STATE:-.secondmate}/round-state.md`).
   - The **maker prompt closing boilerplate** (SKILL.md, appended to every maker invocation) is what actually
     writes and reads that continuity state: every maker atomically writes `round-state.md`'s four prose
     sections (Objective, Active, Blocked, Next Move), and — only when the task decomposed into checkable
     sub-goals — a cumulative, current-state `feature-list.json` ledger (`{id, description, status,
     verified_by, round}`, same atomic temp-file+mv idiom, optional and never required for a single-round
     task). Both files are injected back into every subsequent prompt (first round, fix round, or restart)
     via the identical conditional pattern in SKILL.md's command-substitution block —
     `$([ -f <path> ] && cat <path>)` — never an unconditional cat: `round-state.md` produces real content
     from round 2 onward, once the maker has actually written one; `feature-list.json` produces real
     content only for a task that decomposed into sub-goals and created one, and zero bytes for every
     other task, including any task's own first round. Before that, the
     boilerplate requires a **session-startup checklist**: read both files
     if present, check `git log` for committed work the handoff might not mention, and re-run the test/build
     command if the handoff doesn't already show a fresh result — treating both files' claims as
     self-reported, not verified. It also enforces a **premature-victory guard**: a maker cannot reply DONE
     on code inspection alone — it must show an actual test/build/live-check result, either as a
     `feature-list.json` `verified_by` citation or named in round-state.md's Active/Next Move section.
     It also holds the maker to **two conduct rules**: never tamper with a test to force it to pass
     (including indirectly, via a mock/stub/fixture that stops it exercising real behavior), and keep
     git hygiene tight (stage only exact files by explicit path, never a blind `add`/`commit -a`, never
     force-push in any form) — stopping to record a stuck Blocked entry rather than silently retrying a
     failing approach a third time.
   *Guards against:* hung rounds stalling an unattended run; models spinning on the same broken action forever;
   a restarted maker re-doing already-committed work or trusting an untested self-reported claim; a maker
   declaring victory without having run anything; a maker faking a passing test or blind-staging/force-pushing
   its way past a real failure.

4. **Check.** The diff is trimmed with `prune-output.sh` (model-free head/tail truncation), then
   `launch-checker.sh` runs the cross-model, edit-locked checker with the verdict-envelope contract injected
   (and optional `--raw-spec` / `--raw-spec-text` carrying the verbatim original ticket/AC before the supervisor's
   standing addendum, so the supervisor is never a single point of spec misinterpretation);
   its model comes from `bin/models.py resolve --tier <tier> --role checker` (tier-aware, fail closed — no
   hard-coded default).
   `launch-checker.sh` invokes `pi` with `--mode json` (after caller args, so caller's `--mode text` cannot override)
   and pipes the output through `checker-progress.py` to filter progress to stderr (live tool execution updates)
   while forwarding the final review text to stdout. The checker's final output must end with a machine-readable block:
   ```json
   {"verdict":"pass|fail|error|refused","findings":["..."],"diagnostic":"..."}
   ```
   `verdict.py` parses it and exits `0` / `1` / `2`. The supervisor branches on the exit code, never on the
   checker's prose. On `fail`: the supervisor reads findings, synthesizes a concrete fix plan, and routes it to the
   **task-scoped maker agent** (`sm-pi-<task-id>` or `sm-<task-id>`) — never fixes inline. The supervisor
   never writes project code. On `error`/`refused`: fix the checker invocation or escalate; do not loop back
   to the maker. Every fix round re-runs Check with refreshed `--live-text` and a unique round marker.
   If no checker harness is installed, `launch-checker.sh` signals `SM_NO_CHECKER_HARNESS` and
   the supervisor falls back to a second Claude model as the checker, in-session: weaker (same vendor) but the
   maker is still not the checker, and the verdict is still machine-read. After every verdict, `log-round.sh`
   appends one structured record (task, round, maker kind, verdict, caller-supplied finding-category tags,
   optional cost/duration) to the append-only `audit/metrics.jsonl` — the same round the prose audit trail
   in step 8 will also describe, but queryable across tasks instead of only readable as free text.
   *Guards against:* correlated blind spots (different model); a checker that mutates the code (edit-locked);
   non-deterministic adjudication (structured verdict vs reading vibes); round-level patterns (recurring
   finding categories, verdict rates) only visible by re-reading prose across every past task.

5. **Gate.** Before anything integrates, `verify-gate.sh` re-derives ground truth from the worktree: clean
   tree, non-empty diff vs base, tests green, and the **exact commit the checker reviewed still equals HEAD**
   (`--checked-sha`).
   *Guards against:* the deadliest hole in naive loops, a maker pushing new commits after the checker approved,
   so you merge unreviewed code. If the head moved, the gate refuses and demands a re-check.

   *A note on concurrency:* if the supervisor ever runs multiple independent sub-agent-supervisors in
   parallel (each finishing its own task's maker/checker/gate loop in its own worktree/branch around the
   same time), `verify-gate.sh` itself is unmodified and still called exactly as it already exists — but the
   *integration* step (6/7 below) routes through `bin/merge-sequencer.sh` instead of a bare `git merge`, so
   concurrent landings onto the same `main` are serialized rather than racing.

6. **Hold.** Every risky or outward-facing decision (merge, deploy, delete) becomes a durable record via
   `hold.py hold`, resolved only by `hold.py answer`. A SessionStart hook surfaces open holds at the start of
   every session. `hold`/`answer` accept an optional `--sha` that binds a decision (and its id) to the exact
   commit the human was shown; `answer` then must supply a matching `--sha`, so an approval can't be silently
   reattached to a different, later commit. Every `hold` also prints a provenance **token** — a deterministic
   hash of the hold record's own immutable fields (id, ts, task, q, sha/batch entries), re-derivable from the
   persisted ledger record alone — surfaced again by `open`/`next` next to the hold; `answer` REQUIRES a
   matching `--token`, so an approval can't be forged from a bare leaked/guessed id, only from the hold a
   human actually saw. `hold.py next` hands back exactly one oldest-still-open decision
   at a time, for callers (human or future multi-task dispatcher) that need to process holds one at a time,
   in order, without racing each other over the full `open` list. A successful `answer` prints an advisory
   one-line reminder that the decision should represent a genuine human call — it cannot verify who is
   actually behind the keyboard, so it can only remind, never enforce; a self-answered hold is a real,
   recorded incident class (`bin/audit-log.py search "self-answered"` finds it in `audit/decision/`).
   *Guards against:* a pending human decision being lost when a session dies (the human, not the agent,
   closes the gate); an approval given for one code state being silently applied to a different one that
   landed later; multiple concurrently-open holds being answered out of order or by the wrong caller; an
   answer forged from nothing but a bare hold id that was read or guessed, with no real provenance behind it.

7. **Integrate.** Only after `verdict == pass` and a `PASS` gate and an answered hold. `scout` tasks stop at a
   report and never reach here. When more than one sub-agent-supervisor may finish and try to integrate around
   the same time, integration goes through `bin/merge-sequencer.sh` rather than a bare `git merge`: before doing
   anything else, it validates that `--worktree` is an ACTUAL linked worktree of `--repo` — sharing the same
   `git-common-dir` (compared via `pwd -P` so a symlinked tmp-dir prefix like macOS's `/tmp` → `/private/tmp`
   can't cause a false mismatch), not merely an independent clone of the same repository. Commit SHAs are
   portable across clones, so an independent clone could otherwise pass `verify-gate.sh`'s own freshness check
   entirely against its own, possibly stale, local refs, while the real merge lands into `--repo`'s actual,
   newer state — silently bypassing the whole "review is fresh relative to what actually gets merged"
   guarantee. It then takes a
   singleton mkdir-based lock **anchored to `--repo` by default** (`<repo>/.secondmate/merge-sequencer.lock`,
   bounded wait, no auto-steal on a stuck lock — a human removes it manually), and **re-invokes
   `verify-gate.sh` fresh, inside that lock**, immediately before the actual merge. Right before that real
   merge (never on `--preflight-only`, which is read-only by design), it prints an advisory reminder to
   confirm `.claude-plugin/plugin.json`'s version and `README.md` / `docs/REFERENCE.md` / `docs/ARCHITECTURE.md` docs are synced — a static
   textual echo, not a diff/history check; this repo's own CLAUDE.md already requires that sync before
   every push, and a missed bump is a real, recurring incident class (searchable in `audit/decision/` via
   `bin/audit-log.py search`). Anchoring the lock (and
   the ledger) to `--repo` rather than to the calling process's own ambient CWD matters because the realistic
   invocation pattern is a sub-agent-supervisor running with its CWD set to its OWN worktree (as every maker
   launched via herdr already does) — two siblings each invoking `merge-sequencer.sh` from within their own
   worktree but targeting the same `--repo` must resolve to the same lock, or they never actually serialize
   against each other at all. That fresh re-invocation — not the lock itself — is the entire
   correctness guarantee: `verify-gate.sh`'s own `git rev-parse` of `--base` is executed at call time, which is
   already fresh for this repo's real topology (one local `.git` shared by the primary checkout and every
   worktree). The lock's job is efficiency/ordering/clean-failure UX. On a fresh refusal it prints `verify-gate.sh`'s
   output verbatim and exits — no internal retry, no rebase-in-place, because a rebased diff is by definition a
   new, unapproved diff; the calling supervisor re-diffs and gets a fresh checker approval instead. Right after
   the gate passes, it independently confirms **`--branch` itself resolves to exactly `--checked-sha`** —
   `verify-gate.sh` only vouches for `--worktree`'s own HEAD, it has no opinion on the separate `--branch`
   argument that is actually merged, so without this check `--branch` could name any other, never-reviewed
   branch and this script would merge that instead of the reviewed commit; a mismatch refuses (`BRANCH_MISMATCH`,
   exit 1) exactly like a gate refusal. It then confirms `$repo` itself isn't already mid an unrelated,
   in-progress merge or otherwise dirty for a reason this invocation didn't cause (checks for a pre-existing
   `MERGE_HEAD` and a non-clean `git status` — with the EXACT path of the self-created lock directory under
   `--repo/.secondmate/` deliberately excluded via a literal git pathspec (and, only for an `SM_MERGE_LEDGER`
   override naming a non-tolerated path inside the repo, or under `SM_STRICT_CLEAN=1`, the ledger file too; the
   default `audit/merge-ledger.jsonl` is NOT excluded — it is classified as tolerated ledger dirt, see "Concurrent
   ledger writers and ledger-only dirt"), so the lock never trips this script's own dirty-check;
   deliberately exact-path, not basename, since a basename-only exclusion would wrongly swallow any
   unrelated path elsewhere in the repo that merely shares that name) — refusing immediately (exit 2) and never attempting its own
   merge if so, because a bare `git merge` failing for THAT reason looks identical to a fresh conflict, and
   calling `merge --abort` on a conflict this invocation never started would destroy a human's own unresolved
   conflict resolution. A failed `git merge` from THIS invocation's own attempt (a genuinely different
   failure class from a gate refusal — `verify-gate.sh` doesn't check mergeability) aborts cleanly and leaves
   `main` untouched — but WHICH reason code it's logged under depends on whether a real content conflict
   actually happened: `git ls-files -u` (unmerged paths) non-empty means a genuine conflict (`MERGE_CONFLICT`);
   empty means git refused before ever attempting a real three-way merge, most commonly a repo-configured
   `pre-merge-commit` policy hook (sign-off requirements, commit-message linting, etc.) — classified as
   `MERGE_REJECTED` instead, quoting git's own actual output, so a human/dispatcher reaches for the right
   remediation (fix the policy issue) rather than a conflict-resolution path that was never applicable. The
   push to `origin` happens *inside the same lock*
   as the local merge, closing an out-of-order-push race between siblings. A push that fails for any OTHER
   reason (e.g. a hook/protected-branch rejection) never reverts an already-landed local merge — only the push
   needs a manual retry. A push that fails specifically because origin genuinely advanced between merge and
   push (requiring BOTH a race-shaped keyword AND git's own bare `[rejected]` structural summary line, never a
   keyword alone -- arbitrary local text, whether from a hook, a transport helper, or a proxy, has no reason
   to replicate that exact git-generated line; distinguished from a hook/protected-branch rejection even
   when its own message happens to contain a race-shaped word, and from a genuine concurrent server-side
   ref-transaction race via git's own client-generated rejection reason rather than any hook-influenced text)
   is recovered automatically: the singleton lock stays held through the ENTIRE recovery sequence (never
   released mid-recovery — an earlier revision released it per-attempt, letting a second concurrent
   invocation mutate the same primary checkout while the first was still recovering), fetch, merge
   `origin/<base>` in with a distinctive `merge-sequencer: race recovery (attempt N/3)` commit, retry the
   push — bounded at 3 total attempts (the initial push plus 2 retries, never a 4th); the retry loop only
   continues when a failure is still affirmatively race-shaped, never by default, so an unrelated failure
   mid-recovery (a hook rejection, an auth/network error) escalates immediately instead of burning a
   pointless further attempt. **Accepted limitation:** a LOCAL `pre-push` hook (client-side, carries none of
   the "remote: " framing this classification relies on) can defeat this text-based detection entirely — if
   `$repo` has (or at any point during the invocation acquires) one, race auto-recovery is disabled for that
   repo; checked before the first push AND monotonically re-checked (never reset once true) before every
   retry, so a hook can't evade detection either by deleting itself afterward or by only appearing
   mid-recovery. The one thing that stays un-closed: the exact instant between any single sample and the push
   it's immediately followed by. A separate, broader accepted limitation: every classifier here trusts that
   `git` in `PATH` is the genuine, unmodified system binary -- a PATH/transport-helper substitute could
   fabricate any of these structural markers, the same class of threat `bin/caffeinate-guard.sh` already
   declines to defend against. `--preflight-only` runs `git merge-tree --write-tree` against a
   freshly-fetched `origin/<base>` to detect a conflict before ever acquiring the lock or touching `$repo`'s
   working tree, index, branch refs, or ledger (`--branch` must still resolve to exactly `--checked-sha`) —
   read-only with respect to those five things specifically, not with respect to fetch's/`merge-tree`'s own
   ordinary git-internal footprint (`.git/FETCH_HEAD`, downloaded objects, an unreachable dangling
   merge-result tree), which is outside that guarantee. Every attempt (success or failure) appends
   one JSONL record to `audit/merge-ledger.jsonl` with a closed reason-code enum
   (`SUCCESS`/`GATE_REFUSE`/`BRANCH_MISMATCH`/`MERGE_CONFLICT`/`MERGE_REJECTED`/`PUSH_FAILED`/`PUSH_RACE_RECOVERED`/`PUSH_RACE_EXHAUSTED`/`LOCK_TIMEOUT`, plus `HOLD_MISMATCH`/`PR_PUSH_FAILED`/`PR_CHECKS_FAILED`/`PR_TIMEOUT`/`PR_MERGE_REFUSED` in PR mode) for later automated triage. With `--via-pr` the merge goes through a GitHub pull request instead of a direct push — see "PR mode" below.
   A ledger-write failure itself (e.g. its directory colliding with a tracked file) never fails an
   otherwise-successful merge — it prints a loud `WARNING` to stderr naming the ledger path rather than
   silently reporting overall success with a missing audit record.
   *Guards against:* two sibling integrations racing onto the same `main`; a checker approval going stale
   between the last fresh check and the actual merge; a rebase silently invalidating an already-approved diff;
   a network/push hiccup triggering a destructive auto-revert of already-verified, already-landed code; merging
   an unreviewed `--branch` that never matched the actually-reviewed commit; destroying a pre-existing, unrelated
   conflict on `$repo` that this invocation didn't create; an independent/stale clone passed as `--worktree`
   defeating the freshness guarantee by passing `verify-gate.sh`'s check against its own stale local refs
   while the real merge lands into `--repo`'s actual, different state.

8. **Teardown.** Immediately after integration, close everything created for this task with ONE fail-closed
   command from the primary checkout (same invocation for a supervisor or an operator who took over):
   ```bash
   TOK=$(bin/claim-ledger.py token --task-id <task-id>)   # open claim's token, empty+nonzero if none
   bin/close-out.sh --repo <repo> --task-id <task-id> --owner <owner> --token "$TOK"
   ```
   `close-out.sh` verifies before it destroys: the branch must be merged into the integration base and
   the worktree clean; the worktree goes via `herdr worktree remove` (panes close with the workspace) or
   plain `git worktree remove`; the branch via plain `-d`; the claim is released with the token and kept
   open while the branch is unmerged (unmerged work is still owned work). Exit 0 = torn down or nothing
   left; exit 1 = REFUSE with every failing condition listed. `bin/close-out.sh --selfcheck` proves the
   fail-closed paths hermetically. A merged task that leaves a worktree, branch, or claim behind is
   incomplete. The worktree must not outlive its task.
   `bin/teardown-check.sh --task-id <id> --repo <repo>` runs immediately after as an advisory confirmation:
   it independently checks whether a git worktree, the `sm/<task-id>` branch, a herdr pane/agent, or a
   `claim-ledger.py` entry for this task-id is still around — exit 0 clean, nonzero if anything's still
   present, per its own printed report; exit 3 means UNKNOWN/UNVERIFIED and is NOT cleanup success.
   It cannot verify HOW anything got left behind, only THAT it did; the supervisor decides how to
   resolve a nonzero report. An unreachable Herdr check blocks a success exit. For an intentionally
   headless task, explicitly pass `--no-herdr` to skip that check rather than claiming absence. **Accepted limitation:** its herdr
   check covers maker agents only (`sm-<task-id>`/`sm-pi-<task-id>`) — a leaked visible checker pane
   (the "Checker pane" recipe's `herdr-pane.sh split`) has no task-id-derived identity anywhere in this
   repo's current herdr integration, so it's invisible to this check and would report clean; closing that
   would need a new pane-naming/discovery convention touching the shared checker-pane recipe every task
   uses, out of scope here.

   **IMPORTANT:** `caffeinate-guard.sh stop` is SESSION-SCOPED, not per-task. Call it ONCE yourself, directly,
   only after you have confirmed EVERY task/worktree in that batch has been torn down. Never call `stop` inside
   a task's per-task teardown — sibling tasks may still be running and need sleep prevention.
   *See the Roles section above for the session guard lifecycle.*

9. **Audit trail.** After teardown, in the **primary checkout** — not the worktree, so no commit advances
   the checked SHA — file one entry per task via `bin/audit-log.py add --type flow ...` (orchestration:
   maker path, models, rounds, outcome) and `bin/audit-log.py add --type decision ...` (what the maker
   decided, checker findings, gates auto-approved or escalated). Each entry is written verbatim to its own
   file under `audit/flow/<task>.md`/`audit/decision/<task>.md` — a lookup-only structure, never appended
   to a monolith. Only the generated, size-capped `audit/INDEX.md` (last N entries per type) is `@`-imported
   in `CLAUDE.md` and auto-loaded into every session; full history is retrieved on demand with
   `bin/audit-log.py list|search|show`, never loaded in bulk. `audit/metrics.jsonl` (via `log-round.sh`,
   step 4) accumulates alongside them as the structured counterpart — same append-only convention, but one
   JSON line per round instead of one file per task. Commit separately. Skip for trivial one-shot edits.

10. **Lesson feedback.** `lesson-lookup.py` is only half a feedback loop without this step: it injects
   lessons into every maker prompt (step 0d/step 4's fix rounds, via `--task-id` so the injection itself
   gets logged to a shared ledger) but, on its own, never learns whether any of them actually helped. In
   the SAME commit as step 9's `bin/audit-log.py add` update, the supervisor checks that
   injection ledger for this task-id's entries, and for each lesson it has direct, specific evidence about
   — the mistake it describes genuinely recurred anyway, or was concretely avoided because of it — tags it
   `${CLAUDE_PLUGIN_ROOT}/bin/lesson-lookup.py tag --lesson-id <id> --outcome helpful|harmful`. This is the
   supervisor's own observation of THIS task, never an automated correlation against `audit/metrics.jsonl`,
   `verdict.py` output, or anything else — no such correlation logic exists, matching the ACE/`tag_skill`
   evidence-discipline pattern this mechanism is modeled on: leaving a lesson untagged is always fine,
   tagging on a guess is not. `tag` increments that lesson file's own `helpful_count`/`harmful_count`
   frontmatter via a surgical, atomic (temp file + rename) text edit, never a full YAML round-trip, so
   every other line — tags, evidence, earned-in, the body — survives byte-for-byte. Future lookups render
   each selected lesson's rendered success rate and deprioritize (never exclude) a lesson that's never once
   been marked helpful, relative to ones that have.
   *Guards against:* an injected checklist that only ever grows and is never pruned by evidence of what
   actually works; a proven lesson getting crowded out of the cap by a merely relevant-sounding one that's
   never actually helped.

## Scope guard

> **⚠️ Scope guard covers both Claude Code makers and pi makers.**
> `scope-guard.py` is a Claude Code PreToolUse hook (wired via `hooks/hooks.json`). `scope-guard-extension.ts` is
> a pi extension using the `tool_call` event (activated via `--extension "${CLAUDE_PLUGIN_ROOT}/bin/scope-guard-extension.ts"` in the pi maker launch command). Both activate via the same `mark-maker.sh` marker convention and enforce
> the same confinement rules. **Neither provides OS-level sandboxing.** A deliberately adversarial user can always
> find an encoding that bypasses string-heuristic checks. See docs/SCOPE-GUARD-PI.md for full details.

- **Activation is explicit, not inferred, and lives OUTSIDE the worktree it guards.** `bin/mark-maker.sh`
  is the single shared marking call — `new-worktree.sh`, `herdr-pane.sh spawn`, and the `herdr worktree
  create` + pi-maker path (SKILL.md step 2) all route through it, so marking can't drift out of sync across
  launch sites. It writes a marker file under a fixed, supervisor-controlled directory (default
  `~/.secondmate-markers`, override with `SM_MARKER_ROOT`), keyed by the worktree's realpath — never inside
  the tracked working tree, and never inside git's per-worktree admin dir either (an earlier revision put it
  there, but that path is still reachable via git commands run inside the worktree). Because the marker
  lives outside the worktree root entirely, the scope check below already denies any Bash/Edit/Write call
  the marked session makes against it — no separate persistence or env-var mechanism needed, and unlike an
  env var, a file on disk survives the fact that every `PreToolUse` hook invocation is a brand-new
  subprocess. The hook is a no-op unless the marker is present, so the supervisor's primary checkout, and
  any worktree secondmate didn't create, are completely unaffected. `mark-maker.sh` itself refuses to mark
  anything that isn't an isolated *linked* worktree — it compares `git rev-parse --git-dir` against
  `--git-common-dir` (equal ⇒ this is the primary checkout, refuse) — so a caller can't accidentally
  scope-guard the supervisor's own session by passing the wrong `--cwd`. And every marker-installation
  failure propagates: `herdr-pane.sh spawn` aborts rather than starting an agent that looks scoped but
  isn't (an earlier revision swallowed this with `|| true`).
- **Scope check.** Every `Bash`/`Read`/`Edit`/`Write`/`NotebookEdit` call in a marked session has its
  resolved path(s) checked against the worktree root (symlinks and `..` resolved via `realpath`). Outside
  the worktree → deny. Bash commands get a token-level scan (not a full shell parser) that also looks inside
  common evasions — shell variable indirection (`d=/etc; cat $d/x`), command substitution, inline
  interpreter one-liners (`python3 -c "..."`, `node -e "..."`), and any pipeline whose *final stage* is a
  shell interpreter (`sh`/`bash`/`zsh`/`dash`/...) — denied regardless of what feeds it (`printf`, `echo`,
  `cat`, `base64 -d`, `curl`, anything), because what a piped-in script will do can't be verified without
  executing it — plus a small denylist for credential-store commands with no filesystem path to catch
  (`security`, `gh auth`). `sh`/`bash`/`zsh`/`env -c "<code>"` **and** `eval "<code>"` both recurse the
  *entire* check (paths, credentials, interpreter code, pipelines) against the wrapped string, so wrapping
  a denied command once doesn't launder it — `~/.ssh`, `~/.aws`, etc. are already denied by the general path
  check since they resolve outside any worktree. `SM_MAKER_ALLOW_CREDS=1` is the explicit opt-in past the
  credential denylist.
- **Fail-open at the activation layer, fail-closed at the decision layer.** Can't parse the hook payload, or
  git/cwd is unavailable? Allow — a broken hook must never brick tool calls in unrelated sessions. Once a
  session is confirmed as a maker, anything unresolvable (unbalanced quoting, an unexpanded shell variable
  in a path-looking token, malformed tool input like a list where a string is expected) denies rather than
  crashing or guessing — the decision logic runs inside a try/except so no exception path can skip the deny.
- **This is a deterrent, not a sandbox — a permanent limitation, not a punch list.** `check_bash()`
  recognizes common and *literal* command and credential patterns only — a fixed vocabulary of shell
  tokens matched against the literal text of the command string. It is not a shell parser, not data-flow
  analysis, not an OS sandbox. Every round of "found a bypass, added a check for it" converges on the same
  wall: a fixed vocabulary of literal patterns cannot enumerate every way a command line can reach a file
  or a credential. It does **not** reliably catch, and will not be extended further to chase:
  - **Alternate redirection syntax** — e.g. `cat</etc/passwd` or `>/etc/foo` with no space before the
    operator; a path fused to a redirection operator is a token shape the scanner doesn't recognize.
  - **Indirect/deferred execution** — e.g. `find . -exec cat /etc/passwd \;` or
    `... | xargs -0 sh -c 'cat "$0"'`; the program invoked arrives as *data* at runtime (an `-exec`
    argument, an `xargs`-substituted parameter), not as a literal token visible ahead of execution.
  - **Interpreter code that shells out via a library call** — e.g. `python3 -c "import os;
    os.system('cat /etc/passwd')"`, Node's `child_process`, or Ruby/Perl backticks, run through an
    interpreter flag this hook already scans as *text* for path-like substrings — it doesn't parse the
    code, so a call reaching a file through the language's own exec API instead of visible path text
    defeats it.

  These three are representative, not exhaustive — new instances of the same three root causes (an
  unrecognized token shape, runtime-only data, a nested interpreter's own execution API) will keep
  surfacing for as long as this is a string heuristic. This is accepted and permanent, not a queue of gaps
  awaiting the next patch. Separately, there's a **symlink TOCTOU**: this hook approves a call *before* the
  tool's actual file operation runs, with no way to atomically bind the check to that later operation — a
  symlink that resolves in-root at check time could be swapped to point outside the worktree before the
  tool opens the file. Closing those at the kernel boundary uses `bin/os-sandbox.sh` (macOS Seatbelt `sandbox-exec` /
  Linux `bwrap` write confinement around `<wt>`), while this hook intentionally stays a fast heuristic guardrail
  rather than chasing more pattern-matching. What this hook *does* raise is the cost of accidental or unsophisticated scope
  violations — the incident it actually defends against — not completeness against an adversarial command line.

  > **Shell whitespace variations:** The tokenization heuristic only splits on plain spaces; tabs/other whitespace
  > characters are not guaranteed to be caught as word separators. This is a documented, accepted limitation
  > matching the same decision made for `scope-guard.py`'s Bash heuristic — not a bug to be patched.

## Invariants that make it trustworthy

- **Maker is not checker, cross-model.** Enforced by launching the checker as a different harness/model,
  physically read-only (`--exclude-tools edit,write`).
- **Deterministic gating.** The merge decision is a function of exit codes and a SHA comparison, not model prose.
- **Fail-closed.** Every guard refuses on ambiguity: the gate refuses if the SHA moved, loop-guard aborts if not
  converging, exhaustion never reads as success, the checker returns `refused` rather than hanging when blocked.
- **Restart is a non-event.** Decisions, loop state, and audit trails are on disk (`decisions.jsonl`,
  `.secondmate/`, `audit.jsonl`); nothing lives only in chat.
- **Human owns risk.** Autonomy is explicit and scoped; merges and destructive actions always escalate.
- **A maker cannot leave its own worktree.** Both `scope-guard.py` (Claude) and `scope-guard-extension.ts` (pi) deny any file/command touch outside the worktree and any credential-store command, activated only by an unspoofable marker — the supervisor's own session is never affected.

## Failure modes it defends against

| Failure mode | Defended by |
|---|---|
| Model misses its own bug | cross-model checker (different family) |
| "Done" on unverified code | verify-gate re-derives ground truth |
| Merge of code the checker never saw | exact-SHA match in verify-gate |
| Agent spins on the same broken action | loop-guard stuck-loop abort |
| A round hangs forever | run-round timeout + idle watchdog |
| Pending decision lost on restart | durable holds + SessionStart hook |
| A stale/reload-pending secondmate plugin going unnoticed because a human never runs `/secondmate-doctor` | `bin/session-staleness.sh` SessionStart hook surfaces `doctor.sh`'s own staleness status automatically every session |
| Checker silently mutates the code | edit-locked checker |
| Context bloats over a long run | prune-output + reasoning one-shots off the supervisor |
| Ambiguous adjudication | machine-readable verdict envelope |
| Maker touches files/credentials outside its scope | scope-guard.py (Claude) and scope-guard-extension.ts (pi), both marker-activated |
| Two sub-agent-supervisors work the same task-id at once | claim-ledger.py's atomic, ownership-checked claim/release |
| Two sibling merges racing onto `main` at once | merge-sequencer.sh singleton lock + fresh re-gate inside it |
| An independent/stale clone passed as `--worktree` silently bypassing the freshness guarantee | merge-sequencer.sh validates `--worktree` shares `--repo`'s `git-common-dir` (a real linked worktree) before doing anything else |
| A pre-merge-commit policy hook rejection misclassified as a content conflict | merge-sequencer.sh checks `git ls-files -u` to distinguish `MERGE_CONFLICT` from `MERGE_REJECTED` |
| A network/push hiccup triggering a destructive auto-revert | merge-sequencer.sh never reverts an already-landed local merge on push failure |
| `--branch` naming a different, never-reviewed commit than `--checked-sha` | merge-sequencer.sh's branch-vs-checked-sha identity check (`BRANCH_MISMATCH`) |
| Destroying a pre-existing, unrelated conflict on the primary checkout | merge-sequencer.sh refuses before merging if `$repo` already has a `MERGE_HEAD`/is dirty; never calls `merge --abort` on a conflict it didn't start |
| The script's own lock directory or ledger file tripping its own dirty-repo guard | merge-sequencer.sh's dirty-check excludes the EXACT path of its lock dir via a literal git pathspec (never a basename match, which would wrongly swallow any unrelated same-named path); the merge ledger is excluded the same way only for an in-repo `SM_MERGE_LEDGER` override at a non-tolerated path or under `SM_STRICT_CLEAN=1` — by default `audit/merge-ledger.jsonl` is classified like the other tolerated ledgers (committed by the next run's audit commit; a rewritten/deleted/symlinked one is refused, exit 2) |
| A ledger-write failure silently reported as full success with no audit record | merge-sequencer.sh prints a loud `WARNING` naming the ledger path; the merge/push outcome is unaffected either way |
| A hold answered without a genuine human behind it going unnoticed | hold.py's advisory reminder printed on every successful `answer` (cannot verify who is at the keyboard, only reminds) |
| Task merges landing on `main` unreviewed (no CI, no protection, conflicts for other users) | opt-in PR mode: merge goes through a GitHub PR, waits for REQUIRED checks, merges with `--match-head-commit` (never `--admin`/`--auto`), refuses unreviewed local-only commits, requires an answered hold bound to the exact sha (`hold.py check-merge`, `HOLD_MISMATCH`) — see "PR mode" |
| A merge landing without plugin.json's version bumped / docs synced | merge-sequencer.sh's advisory pre-merge reminder, printed right before every real merge (never on `--preflight-only`) |
| A worktree/branch/herdr pane/claim believed torn down but actually still present | teardown-check.sh's advisory scan across all four, run right after step 8's teardown commands (maker agents only for the herdr check — a leaked checker pane is not covered, see accepted limitation below) |
| An injected lesson checklist that only ever grows with no way to tell what's actually helping | lesson-lookup.py's `tag`/success-rate/never-helpful-bucket mechanism, fed by supervisor-observed evidence, not automated correlation |
| Two teammates picking up the same remote coding session or Secondmate task, or an agent resuming unverified/prompt-injected colleague state | `bin/handover.py` broadcasts live `active_owner` (`verifying`/`active`) to shared Funes memory with post-push race arbitration, generates a strictly read-only verification pack (`HANDOVER_VERIFICATION.md` + `unpushed-edits.md` with `<untrusted-handover-data>` framing and `[FAILED/REJECTED]` tool-call filtering), and refuses `activate` until a human answers a SHA+bundle-bound `hold.py` gate isolated from `check-merge` |

## Primitives for dispatched sub-agent-supervisors

Dispatch — a fresh sub-agent-supervisor running its own maker/checker/gate/merge loop for one task, in its
own git worktree — is the standard path once the trigger test is met, not a future evolution layered on
top of some other default: the top-level, human-facing supervisor never runs that loop itself. It comes in
two sizes: **solo** (one task, one dispatched sub-supervisor) or **batch** (several genuinely independent
tasks, up to 10 dispatched concurrently, one consolidated hold). `claim-ledger.py` and `merge-sequencer.sh`
are the first two primitives underneath it; the third — the dispatch pattern itself plus
`bin/dispatch-report.py` — is described below, along with a fourth, `bin/progress-ledger.py`, that gives
the top-level dispatcher a way to detect (never recover from) a sub-supervisor that goes silent:

- `bin/claim-ledger.py` — before a sub-agent-supervisor starts work on a task-id, it must `claim` it. Claim key
  is the task-id itself (this repo's existing one task-id : one worktree : one branch (`sm/<task-id>`)
  convention), not a worktree path or a PID. The default ledger location is anchored to `git rev-parse
  --git-common-dir` — the one physical location every worktree of a repo (primary checkout and every
  linked worktree, same mechanism `bin/mark-maker.sh` uses) agrees on — rather than the caller's ambient
  CWD; a plain CWD-relative default would give each herdr-launched sub-agent-supervisor (each running
  with its CWD set to its own worktree) an unshared ledger, silently defeating the whole point. Anchored
  at the common-dir's PARENT only when the common-dir's own basename is literally `.git` (a normal
  repo's or linked worktree's shared .git directory); anchored AT the common-dir itself in every other
  case (a bare repo, whose common-dir resolves to `.` under some other basename; a submodule, whose
  common-dir's basename is the submodule's own name) -- otherwise two unrelated bare repos, or two
  submodules of the same superproject, would collide on the same parent directory.
  `release` requires BOTH a matching `--owner` label AND a matching `--token` (a `secrets.token_hex(16)`
  minted by `claim`/`steal` and printed once) — the owner label alone is just a human-readable
  double-check, not real proof, since any caller can repeat another caller's label string. `steal` is a
  **human-supervised override only** — it requires a non-empty `--reason`, needs no token itself,
  unconditionally closes whatever is open, and appends a distinct `stolen` event so the ledger's history
  stays honest about what really happened. Sidecar `heartbeat` timestamps and read-only `reap --stale-after`
  exist solely as advisory staleness visibility for human/dispatcher watchdogs — there is deliberately **no**
  automated TTL expiry or auto-release anywhere in the script: each real sub-agent runtime (a `herdr agent`,
  an Agent-tool background agent) already has its own liveness mechanism, and a raw OS PID isn't even a
  meaningful concept from this script's vantage point for some of those runtimes. The calling dispatch loop
  is responsible for checking real liveness *before* ever invoking `--steal`. `status` and `steal` share one
  fold-the-ledger-to-open-claims primitive, and `steal` re-folds it fresh, inside the same `fcntl` lock
  `hold.py` uses, immediately before deciding — never trusting an earlier, separately-fetched `status` call.
- `bin/merge-sequencer.sh` — once a sub-agent-supervisor's maker/checker/gate loop is done, it calls this
  to actually land the merge. A singleton mkdir lock anchored to `--repo` (not the caller's ambient CWD,
  same rationale as `claim-ledger.py`'s own anchoring) serializes concurrent merge attempts; inside the
  lock, `bin/verify-gate.sh` is re-invoked completely unmodified — its own fresh `git rev-parse` of
  `--base` at call time IS the entire "review is fresh relative to what actually lands" guarantee, no
  extra machinery needed for this repo's single-local-`.git`-shared-by-worktrees topology. `--worktree`
  is validated as an ACTUAL linked worktree of `--repo` (matching `git-common-dir` via `pwd -P` physical
  paths) before any of that even runs, closing a real gap where an independent, stale clone could pass
  the freshness check against its own outdated local refs while the real merge landed into `--repo`'s
  genuinely different state. `--branch` itself must resolve to exactly `--checked-sha` (verify-gate.sh
  only vouches for `--worktree`'s own HEAD, not for whatever string `--branch` happens to be). A merge
  failure is classified by `git ls-files -u`: real unmerged paths mean a genuine `MERGE_CONFLICT`; none
  means git refused before attempting a real merge (e.g. a `pre-merge-commit` policy hook), classified as
  `MERGE_REJECTED` instead so a human/dispatcher reaches for the right remediation. `git push` happens
  inside the same lock (no out-of-order-push race); a push failure never reverts an already-landed local
  merge. Every attempt appends one closed-enum JSONL record to `<repo>/audit/merge-ledger.jsonl`
  (anchored the same way as the lock); a ledger-write failure warns loudly on stderr rather than either
  failing the whole operation or silently vanishing.
- `bin/progress-ledger.py` — self-reported `{task-id, phase, ts}` checkpoint rows, same `fcntl`-locked
  JSONL / `git-common-dir`-anchored-shared-ledger idiom as `claim-ledger.py`. Exists because today's
  Agent-tool background sub-agents give a dispatcher no way to poll a launched sub-supervisor's liveness
  from outside — if one dies silently before ever reaching verify-gate, the dispatcher otherwise gets no
  signal at all. Each sub-supervisor `record`s a checkpoint at four points in its own SOP (`claimed`,
  `maker_started`, `checker_round` per round, and the terminal `verify_gate_pass`, which also carries
  `--checked-sha`/`--checker-verdict-path` for a later consumer to read off that one row). The dispatcher
  never watches continuously — on a `ScheduleWakeup`-driven interval it re-runs read-only `stale
  --threshold-seconds N --task-id ...` for the exact set of task-ids it fanned out, which reports (exit 1,
  one JSON line each) any task-id that has never recorded a checkpoint at all, or whose latest phase's
  timestamp is older than the threshold — exit 0, silent, otherwise. Same disclosure stance as
  `claim-ledger.py`: no heartbeat/TTL logic decides anything, a `stale` hit is a signal to a human, never a
  confirmed crash or an automatic trigger to release/steal/reap anything. This is scheduled detection, not
  real-time monitoring — a hard platform limitation, not a shortcut deferred here. A separate,
  always-exit-0 read-only query, `ready [--task-id ...] [--batch-id ID]`, reports one JSON line per task-id whose LATEST
  phase is exactly the terminal `verify_gate_pass` — the one query a batch dispatcher (see below) needs to
  collect "everything ready to fold into the next batch close" straight off disk, with no reliance on its
  own in-memory batch state; combined with `claim-ledger.py status`'s open-claims list, it survives a
  dispatcher restart/crash mid-batch. `--batch-id` is a new, optional CORRELATION KEY a dispatcher mints
  once per batch and passes to every `record` call for every task-id it fans out (also rendered by
  `latest`/`status` when present) — a task-id's own `--batch-id` binding is IMMUTABLE once first set
  (`record` rejects outright a later call for the same task-id supplying a different value), and
  `ready --batch-id ID` matches against that binding (never just a terminal row), which is what lets a
  restarted dispatcher tell "ready for THIS batch" apart from an unrelated batch's or a solo dispatch's
  own `verify_gate_pass` row, PROVIDED that task-id's own binding stayed internally
  consistent. This is NOT a distributed-uniqueness guarantee: two genuinely different, freshly-claimed
  task-ids from two independent dispatcher processes can still coincidentally bind to the identical
  `--batch-id` value, which no local ledger can distinguish from an intentional co-batching — minting
  `--batch-id` from a UUID (SKILL.md's own guidance) makes that practically negligible, not structurally
  impossible; this is a deliberate, documented scope boundary, not a gap to close further here. Omitting
  `--batch-id` keeps the original no-filter behavior exactly (every ready task-id, regardless of batch).
  `stale`, reused with a
  SEPARATE (larger) threshold against task-ids already at `verify_gate_pass`, doubles as the batch-close
  TTL escalation for a `ready` task-id stuck waiting on a slower sibling — no second staleness mechanism
  was built for this.

### Concurrent ledger writers and ledger-only dirt

Several maker/checker supervisors run in parallel against ONE consumer-repo primary checkout, and the tool-owned
ledger writers dirty it: `audit/metrics.jsonl` (`bin/log-round.sh`), `audit/merge-ledger.jsonl`
(`bin/merge-sequencer.sh`), `audit/lens-coverage.jsonl` (`bin/verdict.py`), `decisions.jsonl` (`bin/hold.py`),
`audit/INDEX.md` + `audit/flow/*.md` + `audit/decision/*.md` (`bin/audit-log.py`) and `audit/reviews/*.json`
(`bin/review-attestation.py`). In a consumer repo these are TRACKED files committed on `main`, so
`merge-sequencer.sh` used to refuse (exit 2, "not in a clean, mergeable state") — sometimes MID-RUN, because the
dirty check runs after the long test gate, by which time another supervisor had logged a round — and agents
hand-committed ledgers and retried. `bin/ledger-lock.py` is now the single place for both halves of the fix:

- **Lock convention.** Every writer takes an exclusive `fcntl.flock` on `<ledger>.lock` (`audit/INDEX.md`,
  `audit/flow|decision|reviews/*` share `audit/INDEX.md.lock`), polled with a bounded wait
  (`SM_LEDGER_LOCK_TIMEOUT`, default 30 s, then a loud failure — never blocking forever) and appends the whole
  line with ONE `os.write` on an `O_APPEND` fd (`ledger-lock.py append`, used by `log-round.sh` and
  `merge-sequencer.sh`; `hold.py` and `verdict.py` already locked and now also emit one write). `audit-log.py` and
  `review-attestation.py` write entries/`INDEX.md`/attestations atomically (same-directory temp + `os.replace`) under
  `INDEX.md.lock`. Existing bytes are never rewritten, so a committer holding the same locks can never see or commit
  a torn line.
- **Tolerated ledger-only dirt.** `ledger-lock.py dirt|commit` tolerate only: the four `.jsonl` ledgers above
  (modified tracked ones must be a PURE APPEND — HEAD's bytes an exact prefix, every new line complete valid JSON;
  an edit, truncation or rewrite of history is refused, never committed), `audit/INDEX.md` (regenerated in place),
  NEW `audit/flow/<name>.md`, `audit/decision/<name>.md`, `audit/reviews/<name>.json`, and `.lock` siblings
  (tolerated, never committed). Anything else — a deleted, renamed, type-changed, symlinked (or symlinked-parent),
  differently-cased, torn or unknown path — is refused.
- **Before the gate.** Inside the merge lock and BEFORE `verify-gate.sh`, `merge-sequencer.sh` commits ledger-only
  dirt itself, by explicit path under the writer locks, as one commit `audit: ledgers right before <task> merge`
  (`(retry N)` for later invocations of the same task; `<task>` is `--branch` minus a leading `sm/`). Mixed dirt
  commits nothing (a refusal never touches the repo/index) and the authoritative check below still refuses it.
  A gate refusal after this commit still exits 1 and the audit commit stays (plain ledger history).
- **During the gate.** The authoritative clean-state check keeps its position (after the gate and the `MERGE_HEAD`
  check), message and exit 2, EXCEPT that ledger-only dirt which appeared during the gate is tolerated: a `NOTE`
  names the paths and the merge proceeds WITHOUT committing/stashing/discarding them (they stay uncommitted, every
  line intact, for the next merge or a hand commit). If the branch itself touches such a dirty file git refuses the
  merge → the usual `MERGE_REJECTED` (exit 3, repo unchanged).
- **After the push** nothing is committed (that would leave an unpushed local commit); the lines wait for the next
  run. The merge's own SUCCESS record is appended as before. `--preflight-only` stays read-only.
- **Strict mode.** `SM_STRICT_CLEAN=1` restores the old behaviour exactly (no early commit, no tolerance, merge
  ledger excluded as before).
- **Not covered.** `merge-sequencer.sh` is the ONLY tool that asserts a clean PRIMARY checkout
  (`verify-gate.sh`/`close-out.sh` check the maker's worktree; `doctor.sh`/`verify-tools-integrity.sh` check plugin
  trees — left alone; the merge-sequencer selfcheck pins this set). Unlocked writers outside this tool set (hand
  edits, other scripts appending to these files) are not covered and, if they tear or rewrite a ledger, are refused
  rather than committed. Consumer repos should gitignore `*.lock`.
- **The merge ledger** (`audit/merge-ledger.jsonl`) is one of the tolerated ledgers: it is NOT excluded from the
  dirty check or the audit commit, so a previous run's records are committed by the next run's audit commit (the
  sequencer's own records are appended after the merge and stay dirt until then — nothing is committed after the
  push) and a tampered one is refused. Only an `SM_MERGE_LEDGER` override at a different, non-tolerated in-repo
  path keeps the old exact-path exclusion.

### PR mode: merging through a GitHub pull request (`merge-sequencer.sh --via-pr`)

Why: pushing every task merge straight to `main` bypasses CI, branch protection and review, and other users of
the repo hit merge conflicts from constant direct pushes. PR mode sends the SAME verified merge through GitHub
instead. It is opt-in per call (`--via-pr`), per environment (`SM_MERGE_VIA_PR=1`) or per repo (`git config --bool
secondmate.mergeViaPr true`); `--direct`/`SM_MERGE_VIA_PR=0` force the legacy push, and with nothing set the
legacy path runs byte-for-byte unchanged (and never calls `gh`). It needs `gh` on PATH and authenticated, an
`origin` whose HOST is exactly github.com (`https://[user@]github.com[:port]/o/r`, `ssh://[user@]github.com[:port]/o/r` or `[user@]github.com:o/r`; lookalike hosts, `github.com@evil` userinfo tricks and file paths are refused, there is no bypass) and `--hold-id ID`; anything missing is exit 2 before any side effect.

Flow (everything up to step 4 is identical to the direct path; steps 5–11 replace `git merge` + `git push`):

1. Take the singleton lock (held for the WHOLE PR lifecycle — see below).
2. `hold.py check-merge --id ID --sha <checked-sha> --task <task>`: the hold must be ANSWERED and bound to the
   exact checked sha (batch hold: that task approved with that `checked_sha`). Else `HOLD_MISMATCH`, exit 1, before
   anything is mutated. With `SM_HOLD_DELTA_EQUIVALENCE=1` (default unset = off) an answered, approved hold may
   also stand for a LATER tip `T`: held sha `H` is an ancestor of `T`; every commit on the first-parent chain
   since `H` is a clean automatic merge of the base branch or touches only `audit/` and `decisions.jsonl`; the
   task's own files (the non-ledger files changed between the merge-base of `H` and the base, and `H`) are
   byte-identical between `H` and `T`; the branch tip equals `T` when `--branch` is given; the history is not
   shallow. Any uncertainty refuses. An accepted delta appends one `hold_reused` line (ev, id, ts, task,
   from_sha, to_sha, base, files_compared, absorbed_base) to the decision ledger and prints one stderr line;
   refusals never write.
3. Early audit commit of ledger-only dirt on the LOCAL base, verify-gate, `BRANCH_MISMATCH`, `MERGE_HEAD` and the
   authoritative dirty check (as in "Concurrent ledger writers and ledger-only dirt").
4. `git fetch origin`; every commit in `origin/<base>..<local base>` must be a ledger-only audit commit
   (subject starting `audit: ledgers`, one parent, only paths `ledger-lock.py tolerated` accepts).
   Anything else would ride into the PR unreviewed → exit 2 listing counts + short shas.
5. An existing OPEN PR for `sm-pr/<task>` is adopted only if the checked sha is an ancestor of its head and its
   tree differs from `git merge-tree origin/<base> <checked-sha>` in ledger paths only; otherwise exit 12. A
   MERGED one is success (no re-merge); a remote branch without an open PR is never overwritten (exit 12).
6. Build `P` = `origin/<base>` + `git merge --no-ff <checked-sha>` in a THROWAWAY detached worktree AT
   `origin/<base>` (removed on every exit path incl. signals). The local base's `audit: ledgers` commits are
   carried into `P` by a merge (a fast-forward when local is merely ahead); a carry conflict is resolved ONLY
   when every conflicting path is a pure-append ledger (`audit/metrics.jsonl`, `audit/merge-ledger.jsonl`,
   `audit/lens-coverage.jsonl`, `decisions.jsonl` — origin's lines, then the local appended lines), anything
   else refuses `DIVERGED` (`MERGE_CONFLICT`, exit 3, nothing pushed). If local `<base>` is behind
   `origin/<base>` with no unpushed ledger commits the primary is fast-forwarded (`merge --ff-only`; a
   refusal only prints a NOTE); the local base is never rewritten. A conflict/hook rejection is
   `MERGE_CONFLICT`/`MERGE_REJECTED`, exit 3, primary untouched.
7. Plain (never force) `git push origin P:refs/heads/sm-pr/<task>`; `gh pr create --base <base> --head
   sm-pr/<task> --title … --body-file …` (task id, hold id, full checked sha, branch, audit-commit count and an
   optional `--summary`; every value is an argv element or file content — nothing is interpolated into a shell
   string or hand-built JSON; no env or token is ever printed).
8. Read-only notes: `gh api …/branches/<base>/protection` (404 = unprotected) and the repo's allowed merge methods.
   The sequencer only merges with a MERGE COMMIT; if merge commits are disallowed → exit 12 (an explicit
   `SM_PR_MERGE_METHOD=squash|rebase` override exists but breaks the lineage). It never changes a GitHub setting.
9. Bounded wait (`--pr-timeout`, default 1800 s; poll `SM_PR_POLL_INTERVAL`, default 20 s) on `gh pr checks N
   --required` (falls back to plain `gh pr checks` if `--required` is unsupported): any failed/cancelled check →
   exit 10 naming the check (merge NOTHING); still pending → exit 11 (PR left open, the next run adopts it); no
   checks at all for 3 consecutive polls → proceed with a NOTE.
10. `gh pr merge N --merge --match-head-commit <P>` (the TOCTOU guard: the head must still be exactly `P`). A
    `BEHIND`/`DIRTY`/`BLOCKED` state or a refusal from GitHub (review required, protection) → exit 12 with gh's
    reason; there is no `--admin`, no `--auto`, no auto-update of the PR branch.
11. `git push origin --delete sm-pr/<task>` (best effort), `git fetch`, then `git merge --ff-only origin/<base>` in
    the primary. If a dirty ledger file blocks the fast-forward it prints a NOTE with the manual command and exits
    0 (the PR merged); nothing is ever reset, checked out or stashed. The ledger gets `SUCCESS` with
    `"via":"pr","pr":N,"merged_sha":…`.

Why `P` is built in a throwaway worktree: the primary checkout holds dirty ledger files that parallel supervisors
keep appending to. After GitHub merges `P` with a merge commit, `P` is an ancestor of `origin/<base>`, so the
primary can fast-forward to it without touching those files — which is impossible if the merge had been made in
the primary and pushed from there, and also keeps the primary's base unadvanced on every failure path (it only
ever gains the increment-1 audit commit).

Why the lock is held across CI: two concurrent PRs appending to the same append-only ledger JSONL would conflict
textually, so PR merges are serialized exactly like direct merges. The cost is that other invocations wait up to
the whole PR lifecycle — callers that may queue should raise `--wait-timeout` (default 300 s).

What rides which PR: ledger entries written BEFORE the sequencer is called (the supervisor's flow/decision/
attestation audit entries, round metrics) are committed by the early audit commit and ride the task's own PR —
the SKILL tells supervisors to write them before calling the sequencer in PR mode. The merge-ledger `SUCCESS`
line (and anything logged afterwards) is written after the merge and stays uncommitted dirt that rides the NEXT
PR; `--audit-followup` / `SM_MERGE_VIA_PR_AUDIT=1` instead opens ONE extra audit-only PR (`sm-pr/audit-<task>`,
title `audit: ledgers after <task> merge`, head = local base + one audit commit, no code) through the same cycle
function and merges it the same way; its failure is only a warning (the merge already happened).

Failure guarantees: in every PR-mode failure the primary's base has NOT been advanced beyond the increment-1 audit
commit or a clean fast-forward to `origin/<base>`, nothing was pushed to the base branch (the selfcheck's fake origin rejects any direct push to `main`, so
`main` can only move through the fake `gh pr merge`), and the throwaway worktree and temp files are removed.
Exit codes: 9 push/PR-create/gh failure (`PR_PUSH_FAILED`), 10 a check failed (`PR_CHECKS_FAILED`), 11 checks
still pending at `--pr-timeout` (`PR_TIMEOUT`), 12 GitHub refused or the PR cannot be safely merged/adopted
(`PR_MERGE_REFUSED`); `HOLD_MISMATCH` is exit 1. A known wart: if a run times out (11) and the NEXT run commits new
ledger dirt as a further audit commit, the adopted PR does not contain it, so after the merge the primary cannot
fast-forward (it prints the NOTE; merge `origin/<base>` by hand).

**Owner setup in GitHub** (the sequencer never changes any of this):

- Branch protection on the base branch requiring a pull request and the CI checks you rely on (the sequencer
  waits for REQUIRED checks only).
- Allow merge commits (the sequencer only merges with a merge commit). Squash/rebase may stay enabled for humans.
- Automatically delete head branches (the sequencer also deletes `sm-pr/*` itself, best effort).
- CI cost: every task merge is one PR and therefore one run of the review workflow (two with `--audit-followup`).
  This repo's own PR suite can take up to ~30 minutes, hence the 1800 s default `--pr-timeout`.
- Required human reviews are never bypassed: with one configured, PR mode ends with exit 12 and the PR waits for
  a reviewer; re-running adopts it.

### The third primitive: dispatch to fresh sub-agent-supervisors + `bin/dispatch-report.py`

Documented in `skills/secondmate/SKILL.md`'s "Dispatch — the standard path once the trigger fires" and
"Dispatch mechanics — solo and batch" sections — this is the ONE path once the trigger test is met, not
an opt-in exception. It comes in two sizes, same mechanism:

- **Solo dispatch** — a human asks to delegate one task's whole loop to a fresh sub-agent-supervisor. That
  one sub-supervisor claims its task-id
  first (`claim-ledger.py claim`, never `--steal`, aborting with `SM_REFUSED:claim-failed` on failure),
  derives every downstream name deterministically from the task-id (`sm/<task-id>` branch,
  `sm-<task-id>`/`sm-pi-<task-id>` agent name, `root_pane` from `herdr worktree create`), runs the
  existing solo SOP completely untouched while recording `progress-ledger.py record` checkpoints
  (`claimed`, `maker_started`, `checker_round` per round, terminal `verify_gate_pass`), opens its OWN
  `hold.py hold` entry once verify-gate passes and waits for a genuine human answer, only then calls
  `merge-sequencer.sh` itself, releases its claim on every terminal path, and emits exactly one completion
  tag: `SM_DONE_MERGED:<sha>`, `SM_DONE_REPORT:<id>` (for zero-diff `spike`/`audit-only` runs verified via `launch-checker.sh --artifact`), `SM_STUCK_NEED_HUMAN:<reason>`, or `SM_REFUSED:<reason>`.
- **Batch dispatch (up to 10, hard-capped, one consolidated hold)** — a human hands the dispatcher
  several genuinely independent tasks. Mechanically ONE Agent-tool call carrying AT MOST 10 tool-use
  blocks — an explicit, non-tunable constant (`N=10`, matching how the earlier `N=2` was itself a
  non-tunable choice before this scaling), each a FRESH (never `fork`) sub-agent. Each sub-supervisor
  claims, derives names, and runs the solo SOP exactly like solo dispatch, but EVERY checkpoint
  it records also carries a dispatcher-minted `--batch-id` (the correlation key shared by every task-id
  in this one batch), and its `verify_gate_pass` checkpoint ALWAYS also carries `--checker-verdict-path`
  — and there it **stops**: no hold, no self-merge, no claim release. It emits
  `SM_READY_UNMERGED:<checked-sha>` instead of `SM_DONE_MERGED:<sha>` and waits. The DISPATCHER then
  (never any individual sub-supervisor):
  1. Collects every `ready` task-id from `progress-ledger.py ready --batch-id <batch-id>` — ledger-driven,
     not in-memory, so a dispatcher restart mid-batch reconstructs that same set; `--batch-id` is what
     keeps this from also picking up an unrelated batch's or a solo dispatch's task's own
     `verify_gate_pass` row, PROVIDED that task-id's own batch-id binding stayed internally consistent —
     `--batch-id` is immutable per task-id and minted from a UUID, which together make an accidental
     cross-dispatcher collision practically negligible, not a structural/distributed-uniqueness
     guarantee (see the primitives section above for the honest limitation this is scoped to).
  2. Closes the batch once every fanned-out task-id has reached a terminal exit code, or a bounded TTL
     elapses first (reusing `progress-ledger.py stale --threshold-seconds <TTL>` against the batch's own
     task-ids to auto-escalate both a genuinely dead straggler AND a `ready` task-id rotting too long
     waiting on one — the same primitive, two purposes, no third mechanism).
  3. Opens exactly ONE `hold.py hold --entries-file ...` batch hold covering every `ready` task-id, each
     entry carrying its own `checked_sha` (the schema EXTENSION described in the component-map row below
     — the original 1:1 `--sha` binding is not dropped, just generalized to per-entry) plus a digest
     `hold.py` itself derives from that entry's own `checker_verdict_path` — never typed fresh.
  4. Waits for a genuine human answer, structured as `hold.py answer <hold-id> --token <tok> --approve
     "..." --reject "..."` — the one token this batch hold printed, binding the answer to this exact
     batch's entries (never per-entry) — every task-id in the batch classified exactly once, never
     freeform prose.
  5. Sequences `merge-sequencer.sh` for each APPROVED task-id only, one at a time, then tears each down
     (`herdr worktree remove`, branch delete, `claim-ledger.py release`, `teardown-check.sh` confirmation).
     A REJECTED task-id's claim, worktree, and branch are untouched — `claimed, needs rework`, resumed in
     the same worktree next round, never silently released.

`bin/dispatch-report.py` is how the dispatcher turns a sub-supervisor's final text into a decision without
ever re-reading its prose: it recognizes the five tags anchored at start-of-line only (a tag echoed
mid-prose can't be mistaken for the real signal), takes the LAST matching line if several appear, and
exits `0`/`1`/`2`/`3`/`4`/`6` (`SM_DONE_MERGED` / `SM_REFUSED` / `SM_STUCK_NEED_HUMAN` / no-tag-found /
`SM_READY_UNMERGED` / `SM_DONE_REPORT`). Exit `4` (`SM_READY_UNMERGED`) and exit `6` (`SM_DONE_REPORT`) are deliberately distinct from exit `0`: reusing `SM_DONE_MERGED` for "reached
the gate but not yet merged" or for a zero-diff research report would falsify the documented "exit 0 = integration done" contract this same
table relies on elsewhere. On `SM_STUCK_NEED_HUMAN` the dispatcher's only allowed action is relaying that
sub-supervisor's own reported reason to the human verbatim, never resolving it itself.

On the headless / not-in-herdr spawn path, `bin/spawn-sub-sup.sh` is the one-shot launcher that composes
the sub-supervisor's prompt from SKILL.md's own Solo/Batch step text, runs the exact proven
`claude -p ... --dangerously-skip-permissions --output-format stream-json --verbose` invocation, extracts
only the final result text from that NDJSON log, and feeds it to `bin/dispatch-report.py` — see the
component map below for the full contract, including its own crash-vs-clean disambiguation and its
batch self-merge violation check.

**Named limitation — detection now exists (self-reported, on a schedule); automatic recovery still does
not.** The dispatcher is required to poll `progress-ledger.py stale --threshold-seconds N --task-id ...`
on a `ScheduleWakeup`-driven interval for every task-id it fanned out (see the primitives section above),
so a sub-supervisor that dies mid-task without ever recording `verify_gate_pass` will eventually surface
as `stale` or `no_progress_recorded`. But this is scheduled detection, not real-time monitoring — it
notices staleness, not a proven crash, since a merely slow-but-alive sub-supervisor looks identical to a
dead one until its next checkpoint lands — and recovery is still entirely manual: a `stale` hit is
relayed to the human verbatim, never auto-resolved. Its claim is not automatically released and its
worktree is not automatically cleaned up — a human must notice and manually run `claim-ledger.py
release`/`--steal` plus manual worktree teardown. Closing the remaining automatic-recovery half of this
gap is a separate, deferred future task, not part of this one. The same limitation applies to batch
dispatch's own TTL-driven close: it forces the DISPATCHER to stop waiting, it never proves a straggler is
dead, and it never auto-releases or auto-tears-down anything on its own.

## Component map

Legacy behavior is described below; the team-mode section above overrides aggregate
writes, automatic ledger conflict resolution, audit followups and direct integration.

| Team component | Guarantee |
|---|---|
| `bin/merge-queue.py` | strict MERGE policy/state, exact-head enqueue, bounded observation; only observed merge succeeds, timeout retains remote work |
| `bin/close-out-evidence.py` | fresh ancestry, exact registered ownership and claim, explicit backend; UNKNOWN never authorizes fallback/cleanup |


| Path | Guarantee |
|---|---|
| `skills/secondmate/SKILL.md` | the SOP the supervisor follows |
| `skills/secondmate-handover/SKILL.md` | governed cross-teammate handover SOP across `claude`, `pi`, and `agy` Supervisors (`list` → `prepare-and-verify` → mandatory `hold.py` human verification gate → `activate` → exact-stage resume → `complete` / `release`) |
| `skills/drift-report/SKILL.md` | read-only, on-demand check of this repo's own `README.md`, `docs/REFERENCE.md`, `docs/ARCHITECTURE.md`, and `skills/secondmate/SKILL.md` docs against its own `bin/` scripts (flags, subcommand-vs-flag form, defaults, selfcheck invocations); reports verbatim-cited divergences or a provenance-stamped "no drift found"; standalone, never wired into the SOP loop |
| `hooks/hooks.json` | SessionStart hold-surfacing + plugin-staleness-surfacing + Funes auto-sync check, PreToolUse scope guard, and Stop / SubagentStop non-blocking background memory sync |
| `bin/scope-guard.py` | confines a marker-activated maker session to its own worktree; denies credential-store commands and common Bash evasions |
| `bin/mark-maker.sh` | the one shared call that drops the scope-guard marker (outside the worktree) — called by every maker-launch site; same convention for Claude and pi |
| `bin/scope-guard-extension.ts` | pi extension version of scope-guard.py — uses `tool_call` event instead of PreToolUse, same enforcement rules |
| `bin/plan-committee.sh` | `--mode full` (6 parallel pi planners) or `--mode plan-of-3` (3 orthogonal lenses + blind shuffled Judge synthesis with `hybrid_grafts`) → `.secondmate/planning/`; fast-fails `<2s` on fatal provider cutoffs (`committee-output.py` exit `3`), retries malformed output once, and protects prior-task output directories |
| `bin/committee-output.py` | multipart-aware pi JSON final-text extraction, fatal provider cutoff (exit `3`) vs transient throttle (exit `4`) classification, and blind `plan-of-3` shuffling |
| `bin/gate-kernel.py` | outside-worktree (`<git-common-dir>/secondmate-state/<task-id>/`) post-condition diff risk escalator (`verify-diff`), `verify-inherited` takeover reconciler, `SM_AGENT_ROLE` child-session guard, and post-LGTM freeze check |
| `bin/worker-loop-guard.py` | 5-layer deterministic worker tool-loop guard (`burst_cap`, `canonical_repeat`, `per_op_budget`, label-stripped `0.1`-rounded `A-B-A-B` stale-call detector, and number-masked `tool_error_streak`) |
| `bin/loop-controller.py` | multi-round trajectory arbitrator, `ESTABLISHED`/`KNOWN FALSE` negative-memory ledger, root-file-safe 1-to-1 lineage `PERMIT_ROUND_4_CLEANUP`, and Path E3a Non-Relaxing Andon vs Path E3b forward clean-slate commit (`prepare-pivot`) |
| `bin/eval-bench.py` | 3-tier behavioral evaluation harness (`--offline` `<5s` `$0` corpus replay, `--live` cross-family canary benchmark with honest `PROVIDER_UNAVAILABLE` exit `3`, and `scorecard` `asset_pin_sha256` telemetry) |
| `bin/new-worktree.sh` | isolated worktree per maker; marks it via `mark-maker.sh` |
| `bin/run-round.sh` | timeout + idle watchdog + audit (used by planners + maker + checker) |
| `bin/loop-guard.sh` | stuck-loop abort + round/spawn caps |
| `bin/models.py` + `bin/models.example.json` | tier-aware maker/checker model resolution from `SM_MODELS_CONFIG` (no hard-coded defaults): `resolve` per role and tier (flag > `SM_*_MODEL` env > tier config), `ponytail-level` per loop round, `show` round disclosure line; R1 family-diversity and R2 frontier-checker rules, fail closed |
| `bin/launch-checker.sh` + `bin/checker-envelope.md` | edit-locked cross-model checker + verdict contract; optional `--raw-spec FILE` / `--raw-spec-text TEXT` injects the verbatim original requirement/AC before the supervisor's standing addendum; exports `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` so any claude-based checker session (harness or fallback) runs with Claude Code per-project auto-memory off — deterministic context every round, never per-cwd accumulated `MEMORY.md` state (pi-based checkers unaffected); pi's `--model`/`--provider` after `--` are refused (exit 2) unless `--allow-model-override --reason TEXT` is given, which appends one `passthrough-model-override` JSON line to `SM_MODEL_OVERRIDE_LOG` (default `${SM_LOOP_STATE:-.secondmate}/model-overrides.jsonl`) |
| `bin/checker-progress.py` | filter pi's --mode json output: progress to stderr, final text to stdout |
| `bin/verdict.py` | deterministic pass/fail/error branching; with `--lenses` cross-checks lens coverage; with `--owner-decisions` emits optional spec-silent escalation items; enforces findings validation for `fail` verdicts (must have file:line or `[NOLOC]`); writes a `git-common-dir`-anchored `audit/lens-coverage.jsonl` ledger shared across every worktree of the repo (override via `SM_LENS_COVERAGE_LEDGER`) |
| `bin/verify-gate.sh` | pre-integration ground-truth gate; team requires declared scope, measured from merge base; exact reviewed SHA, optional `--verdict-file` pre-test verification and `--freeze-task` review-freeze, credential-scrubbed `--test` subshell, `SM_AGENT_ROLE` guard, clean/nonempty committed work, no unfinished Git operations, query failures refuse |
| `bin/scope-drift.py` | read-only endpoint scope report with repeatable `--allow`; enumerates nested untracked paths, refuses malformed glob classes/Git errors; `selfcheck`. The gate separately selects the merge-base comparison |
| `bin/scope-overlap.py` | read-only open-PR exact-name scope comparison across clones (`--repo OWNER/REPO --scope KIND:KEY=OP`); undeclared/invalid scopes remain visible, failed/truncated queries are UNKNOWN. Invalid team mode refuses before remote queries, including the direct fetch API; never reserves/stops other tasks |
| `bin/merge-queue.py` | bounded GitHub MERGE-queue policy discovery/enqueue/observation, exact head pinning; no protection bypass or provisioning. See team-mode queue/exit contracts above |
| `bin/close-out-evidence.py` | team closeout engine: explicit backend, fresh fetched ancestry, exact registered ownership and claim evidence, strict nonblank Herdr workspace/pane identity; refuses unknown evidence and stops partial cleanup before releasing ownership. Invalid mode refuses before any query/write |
| `bin/team-events.py` | opt-in (`SM_TEAM_MODE=1`) immutable event store for multi-clone teams: one uniquely named (`<ts>Z-<host>-<uuid4>`) file per record under `audit/events/<kind>/`, created via temp+`link(2)` (no overwrite, symlink-safe), merged by git with no shared-file conflicts; readers fold legacy aggregate history + events and fail closed on corrupt history (holds additionally on conflicting answers). Used by `log-round.sh` (`metrics`), `verdict.py` (`lens-coverage`), `hold.py` (`hold`), `lesson-lookup.py tag`/`propose` (`lesson-feedback`/`lesson-proposal`; lookup + `lesson-curator.py` count baseline + events); `audit-log.py` writes its index to a local ignored view. Local scope/progress/claim ledgers remain per-machine and do NOT coordinate laptops. Invalid `SM_TEAM_MODE` values are refused, never routed to legacy |
| `bin/ledger-lock.py` | shared ledger writer lock + ledger-only-dirt helper: `append` (bounded `flock` on `<ledger>.lock`, one whole-line `O_APPEND` write), `dirt`/`commit` (tolerated-ledger classification; explicit-path audit commit under the writer locks), `retry-count`; used by `log-round.sh`, `merge-sequencer.sh`, `audit-log.py`, `review-attestation.py` — see "Concurrent ledger writers and ledger-only dirt" |
| `bin/merge-sequencer.sh` | serializes concurrent merges to `main`; validates `--worktree` is an ACTUAL linked worktree of `--repo` (matching `git-common-dir`) before doing anything else, refusing an independent/stale clone; re-invokes `verify-gate.sh` fresh inside a singleton lock immediately before merging; confirms `--branch` itself resolves to exactly `--checked-sha` (`BRANCH_MISMATCH` otherwise); refuses before merging if `$repo` already has an unrelated in-progress merge/dirty state (excluding the EXACT path of its own lock dir — and its ledger file only for a non-tolerated in-repo `SM_MERGE_LEDGER` override or under `SM_STRICT_CLEAN=1` — never a basename match, from that check); on its own merge attempt failing, distinguishes a real content conflict (`MERGE_CONFLICT`, `git ls-files -u` non-empty) from a policy-hook rejection with no actual conflict (`MERGE_REJECTED`), aborting cleanly either way; never rebases, never reverts a landed local merge on push failure; a genuine push race (origin advanced, or a concurrent server-side ref-transaction race — both distinguished from a real hook/protected-branch rejection by git's own client-generated framing, never by the hook's own message text) is recovered automatically, lock held throughout, bounded at 3 total push attempts (`PUSH_RACE_RECOVERED`/`PUSH_RACE_EXHAUSTED`); a LOCAL `pre-push` hook (no `remote: ` framing at all) disables this text-based race detection entirely for that repo, by design — checked before the first push and monotonically re-checked (never reset once true) before every retry, so a self-deleting hook or one installed mid-recovery can't evade it; `--preflight-only` checks for a conflict via `git merge-tree --write-tree` without ever acquiring the lock or touching `$repo`'s working tree/index/branch-refs/ledger; prints an advisory pre-merge version/docs-sync reminder right before every real merge (never on `--preflight-only`); append-only `audit/merge-ledger.jsonl` with a closed reason-code enum, and a ledger-write failure itself is a loud stderr `WARNING`, never a silent loss; `--via-pr` (opt-in) routes the merge through a GitHub PR with CI, an answered-hold check (`hold.py check-merge`) and the lock held across the PR lifecycle, building `P` on `origin/<base>` (never the local base) with local `audit: ledgers` commits carried in by a merge — a carry conflict auto-resolved only for pure-append ledgers (origin's lines first), anything else `DIVERGED` (`MERGE_CONFLICT`, exit 3, nothing pushed) — see "PR mode" |
| `bin/hold.py` | durable human-gate decisions; optional `--sha` binds a single-task hold/answer to an exact commit, `next` serializes one-at-a-time retrieval; `answer` prints an advisory genuine-human-decision reminder on success. Every `hold` also prints a provenance token (a deterministic hash of the hold record's own immutable fields, re-derivable from the persisted ledger record alone) that `open`/`next` likewise surface; `answer` REQUIRES a matching `--token` — a missing or wrong one is rejected with a distinct error that never echoes the expected value, so an answer can't be forged from a bare leaked/guessed id. `--entries-file` on `hold` opens a CONSOLIDATED BATCH hold instead (schema extension, not a replacement — the per-task `--sha` binding still exists per-entry, and the whole batch is capped at 10 entries, the same hard N=10 fan-out cap): a JSON list of `{task_id, checked_sha, checker_verdict_path}` — every entry's `checker_verdict_path` MUST resolve to a genuinely valid verdict envelope per `bin/verdict.py`'s own `read_verdict_with_envelope` — loaded and called directly (never a second, looser, parallel definition of "valid" that a bare `{"verdict": <any string>}` dict could slip through), so the closed verdict-word enum and the findings-shape/location validation for a "fail" verdict are the SAME rules verdict.py enforces everywhere else in this codebase — or the WHOLE `hold` call is rejected (nonzero exit, no ledger write), never a placeholder digest for a missing/unreadable/unparseable/bogus verdict artifact; each entry's digest is machine-derived from that real, already-validated envelope (`verdict`, findings count, the distinct set of files those findings flagged — a faithful blast-radius proxy, since the envelope has no explicit field for that — and `lens_coverage`'s own lens names, the closest thing the envelope has to a category/tag concept) — never typed fresh by whoever opens the hold. `answer <id> --token <tok> --approve "id,id" --reject "id,id"` closes a batch hold structurally (one token for the whole batch, bound to the hold id plus its entries; every entry's task-id classified exactly once — a duplicate within one list, or split across both, is rejected outright, never silently deduped via a set) instead of freeform prose, matching `dispatch-report.py`'s own anti-prose-parsing philosophy |
| `bin/claim-ledger.py` | atomic task-id claims (`claim`/`release --token`/`steal --reason`/`status`) so parallel sub-agent-supervisors never work the same task-id; default ledger anchored to `git rev-parse --git-common-dir` so every worktree of a repo shares one ledger; `release` requires a real token, not just an `--owner` label; same `fcntl` ledger-lock idiom as `hold.py`; building block used by the fan-out pattern (SKILL.md). `claim`/`steal` optionally declare `--scope KIND:KEY=OPERATION` (closed additive `add/extend/modify` vs. destructive `replace/remove/rename/migrate` operation classes; exact string match, never fuzzy; never carried forward across a `steal`); read-only `conflicts --scope ...` (lock-free, like `status`) exits 1 and reports any open claim sharing that scope with an opposite-class operation, exits 0 otherwise — an optional dispatcher pre-launch check for a destructive-vs-additive semantic collision on the same scope, which the textual-only `merge-sequencer.sh` preflight has no way to see (wiring a dispatcher to call it is not yet done); read-only `token --task-id` prints the open claim's release token (same trust level as holding it — requires reading the repo-local ledger) so a supervisor or operator running `close-out.sh` can release what `spawn-sub-sup.sh` claimed; `token` enforces the same `--task-id` charset discipline as claim/release/steal and exits nonzero with a message when the task has no open claim |
| `bin/progress-ledger.py` | self-reported `{task-id, phase, ts}` checkpoint rows for the fan-out pattern (SKILL.md), same `fcntl`-locked JSONL / `git-common-dir`-anchored-shared-ledger idiom as `claim-ledger.py`; `record` appends a checkpoint (`--phase claimed\|maker_started\|checker_round\|verify_gate_pass`, the last optionally carrying `--checked-sha`/`--checker-verdict-path` for a later consumer; any checkpoint may also optionally carry `--batch-id ID`, a dispatcher-minted correlation key repeated on every checkpoint for every task-id in one batch — IMMUTABLE per task-id once first set: `record` rejects outright, at write time, a later call for the SAME task-id supplying a DIFFERENT batch-id, closing batch-id drift/reuse over one task-id's own lifetime; this canNOT by itself stop two genuinely different, freshly-claimed task-ids from two independent dispatcher processes coincidentally binding to the identical value, which is a fundamentally different, harder problem this ledger alone cannot solve without a distributed uniqueness registry — see SKILL.md's own honest documentation and its UUID-minting mitigation); `latest`/`status` folds to each task-id's most recent checkpoint (rendering `batch_id` too, when present); read-only `stale --threshold-seconds N [--task-id ...]` (lock-free, like `claim-ledger.py`'s `conflicts`) reports (exit 1) any given task-id with no recorded checkpoint at all or whose latest is older than the threshold, exit 0 silent otherwise — closes the *detection* half of the fan-out pattern's no-liveness gap (a dispatcher can now notice a silently-dead sub-supervisor on a `ScheduleWakeup`-driven schedule), never the *recovery* half: no automated action, no auto-`--steal`, a hit is relayed to a human verbatim; a batch dispatcher also reuses `stale` with a separate, larger threshold against task-ids already at `verify_gate_pass` to auto-escalate a `ready` task-id stuck awaiting a slower sibling. Read-only `ready [--task-id ...] [--batch-id ID]` (always exits 0 — an information query, not an error signal) reports one JSON line per task-id whose LATEST phase is exactly the terminal `verify_gate_pass`, carrying its `checked_sha`/`checker_verdict_path` — the query a batch dispatcher uses to collect "everything ready for the next batch close" straight off disk, so batch-close survives a dispatcher restart/crash mid-batch with no reliance on in-memory state; `--batch-id`, when given, restricts the report to task-ids BOUND to that exact batch-id — matched against each task-id's own immutable, earliest-established binding, never just its terminal row, and a task-id whose own row history is internally inconsistent is excluded outright regardless of what its terminal row says — which keeps a restarted dispatcher from folding an unrelated batch's or a solo dispatch's task's own ready row into the wrong consolidated hold AS LONG AS each task-id's own binding stayed internally consistent; this is not a distributed-uniqueness guarantee against two independent dispatchers coincidentally picking the identical batch-id for two genuinely different, freshly-claimed task-ids (UUID minting makes that practically negligible, not structurally impossible — a deliberate, documented scope boundary) — omitted, it keeps the original no-filter behavior exactly. `record` also accepts fully optional, strictly additive checkpoint self-report fields: `--cost`/`--tokens`/`--duration-seconds` (finite, non-negative; free-form per-checkpoint numbers, never cumulative, never reconciled with `bin/log-round.sh`'s own separate `--cost`/`--duration`) and `--still-achievable {yes,no}` plus a length-capped `--note` (valid only alongside `--still-achievable`) — rendered by `latest`/`status` only when present, omitted entirely from the row otherwise, and never read by `stale`/`ready` or anywhere else in this codebase |
| `bin/pane-reaper.py` | detector wired into the dispatcher's own staleness watchdog cadence alongside `progress-ledger.py stale` (see SKILL.md) — still **not part of the maker/checker loop itself**. Detects (never acts on) herdr panes/agents that have gone quiet. Verified live: neither `herdr pane list` nor `herdr agent list` exposes any activity timestamp — only the monotonic `revision`/`state_change_seq` counters and `agent_status`. `observe` queries both and appends one `{pane_id, revision, agent_status, state_change_seq, focused, ts}` row per pane to its own `fcntl`-locked JSONL ledger (`SM_PANE_LEDGER`, same `git-common-dir`-anchoring rationale as `claim-ledger.py`) — exit 0, or `ERR_HERDR` (`2`) if herdr itself is unreachable or its output is unparseable, never silently folded into "observed nothing". Read-only `quiet --threshold-seconds N` (lock-free, mirrors `progress-ledger.py`'s own `stale` contract: one JSON line per hit, exit 1 if any, 0 if clean) reports a pane only once its signature has stayed identical across a contiguous run of at least two of its own observations whose earliest is at least N seconds old; a pane with only one observation ever is never reported — insufficient history is kept honestly distinct from "quiet", the same split `progress-ledger.py` draws between `no_progress_recorded` and `stale`. Detection only: never kills, restarts, signals, or otherwise mutates any pane, agent, or process |
| `bin/hold-watch.sh` | detection-only watchdog for a dispatcher that cannot see the parked herdr pane: polls `bin/hold.py open` every `--interval` s (default 30) until `--timeout` s (default 1800) elapse, then gives up — the dispatcher's own out-of-band way to detect an open human-gate hold. On the first match prints the hold's full block exactly as `open` renders it (anchor, multi-line-question continuation lines, batch sub-entries), exit 0; on timeout one cron-friendly `NO-HOLD:` line, exit 3. `--task` is exact equality against hold.py's own task-id charset (an explicitly supplied empty `--task=` is a loud exit 2, never "match any"), never routed through eval/sh. WARNING corruption lines go to its own stderr, never a match. Each poll is bounded by the remaining budget (no deadline overrun on a hung poll), zero-padded numerics are base-10 (capped at one year), and nothing it spawns outlives it (a piping dispatcher sees EOF at exit). Backgrounded SIGINT is POSIX force-ignored and untrappable from bash, so it detects the silently no-op INT trap install via `trap -p INT`, resolves the real interpreter through a bounded, group-tracked child (a mid-resolution TERM reaps the wrapper's whole tree, orphaning nothing), and execs it to reset the disposition — `kill -INT $!` → 130, `kill -TERM $!` → 143. Detection only: never answers a hold, writes to the ledger, or acquires a lock; `--selfcheck`'s real round-trips are structurally confined to its own throwaway scratch ledger (inherited `SM_HOLD_LEDGER` refused, ledger path asserted inside the scratch dir) |
| `bin/doctor.sh` | pre-flight + self-heal: detects missing requirements (herdr, ponytail, adhd) and installs them on demand; detects and fixes AWS Bedrock model-metadata overrides for pi's local `~/.pi/agent/models.json` (kimi-k3 and deepseek-r1 maxTokens values, verified against real Bedrock enforced ceilings); detects skill discovery asymmetry between pi and Claude Code for the current repo's project skills, scanned at ANY depth via `os.walk` (monorepo-safe, matching `bin/sync-worktree-skills.sh`'s own scan of the identical three conventions, so a nested subproject's skill — exactly the kind already backfilled into a fresh worktree by that script — is never silently missed) — pi reads `.pi/skills/` and `.agents/skills/`, Claude Code reads `.claude/skills/` and `.agents/skills/`, so a skill present under only one non-`.agents` convention is invisible to the other harness; rows are keyed by (subproject-relative-path, name), not name alone, so two different subprojects with a same-named skill each get their own unambiguous row (e.g. `packages/widget/foo`); a Claude-only skill gets an offered fix (`bash -c`-run by the generic heal loop) that copies its resolved real content into that same subproject's `.agents/skills/<name>` — never overwrites an existing entry there, never follows a symlink resolving outside the repo root (mirrors `bin/sync-worktree-skills.sh`'s own guard), and never constructs a shell command from a name or relative-path prefix that fails its safe-pattern check (`bin/claim-ledger.py`'s own `[A-Za-z0-9_-]{1,128}` pattern for names) — a Claude-Code-invisible skill (`.pi/skills/` only) is reported with no auto-fix offered; detects secondmate plugin staleness (SHA behind marketplace checkout), heals with `git pull --ff-only` + `claude plugin update`, and warns about the `/reload-plugins` requirement — the same `_detect_secondmate_status` comparison is also exposed machine-readably via `doctor.sh --staleness-json`, which `bin/session-staleness.sh` (below) calls to surface this at every session start without a second copy of the SHA/version diff. Safe aborts on dirty tree, detached HEAD, or non-fast-forward; uses mkdir-based lock to prevent concurrent heals; idempotent fixes preserve unrelated content |
| `bin/session-staleness.sh` | SessionStart hook: prints an advisory one-liner (`secondmate plugin: <status> (<details>) — run /secondmate-doctor to see details`) when `doctor.sh --staleness-json`'s status is anything other than `ok`; silent on `ok`; always exits 0 — never heals, never blocks, mirrors `bin/session-holds.sh`'s own "nothing when there's nothing to report" posture |
| `bin/dispatch-report.py` | parses a sub-supervisor's final output for the fan-out pattern — exactly one of `SM_DONE_MERGED:<sha>` / `SM_DONE_REPORT:<id>` / `SM_STUCK_NEED_HUMAN:<reason>` / `SM_REFUSED:<reason>` / `SM_READY_UNMERGED:<sha>`, anchored at start-of-line (a tag embedded mid-prose does not match), last matching line wins if several appear; exits `0`/`1`/`2`/`3`/`4`/`6` (done-merged / refused / stuck / no-tag-found / ready-unmerged / done-report); `SM_READY_UNMERGED` (exit 4) is a DISTINCT tag/code from `SM_DONE_MERGED` (exit 0) — it means a batch dispatch's sub-supervisor reached verify-gate PASS but did not merge itself, never conflated with "integration done"; the dispatcher acts only on this exit code, never on the sub-supervisor's prose |
| `bin/spawn-sub-sup.sh` | harness-neutral launcher for the headless/not-in-herdr spawn path: builds a sub-supervisor prompt from `bin/spawn-sub-sup-prompt-solo.txt`/`-batch.txt` (SKILL.md's own Solo/Batch dispatch step text, `{{TASK_ID}}`/`{{OWNER}}`/`{{REPO}}`/`{{MODE}}`/`{{BATCH_ID}}`/`{{MAX_CHECKER_ROUNDS}}`/`{{BUDGET_USD}}` substituted — `--prompt-file` can override either; budget caps `--max-checker-rounds N` (default 6) and `--budget-usd C` (default 15.00), both validated as non-negative numbers on pain of exit `2` with `0` meaning unlimited, render into the templates' BUDGET CONTRACT section — instructing the sub-supervisor to record a final `checker_round` checkpoint (`--still-achievable no --note budget-exceeded`) first and then abort with `SM_STUCK_NEED_HUMAN:budget-exceeded` once either cap is met, with a `0` value rendered as the literal word `unlimited`, never a bare `0`), runs `claude -p <prompt> --dangerously-skip-permissions --output-format stream-json --verbose` with cwd `--repo`, logging to `--log-dir`; captures claude's own exit status in the same `if`/`else` `set -e` would otherwise inspect, so a crashed/killed subprocess exits `5` with a stderr banner and NEVER reaches `dispatch-report.py` (never conflated with "ran clean, nothing taggable" = exit `3`); extracts the LAST `"type":"result"` line's `"result"` field from the NDJSON log into a `.result` file and feeds ONLY that to `dispatch-report.py`, relaying its exit code and any `SM_CLAIM_TOKEN:<token>` line (best-effort relay only, never a second source of truth); a `--mode batch` run whose final tag is `SM_DONE_MERGED` instead of the required `SM_READY_UNMERGED` is a detected self-merge contract violation — logged with distinct wording and forced to `dispatch-report.py`'s own exit `2`, never `0`. Never duplicates claim-ledger.py/hold.py/merge-sequencer.sh logic itself; launches exactly one sub-supervisor per invocation (no retry/timeout/multi-task fan-out — the top-level dispatcher's job). `--selfcheck` exercises all of the above via a synthetic `claude` stub on `PATH` plus a drift tripwire comparing the templates' own embedded step-marker counts against SKILL.md's current numbered/lettered step counts. Also exports `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` for the whole process tree (supervisor + every herdr-spawned maker session, via env inheritance) so no session reads/writes Claude Code's per-project auto-memory (`~/.claude/projects/<cwd-slug>/memory/MEMORY.md`) — batch dispatch gets deterministic, identical per-task context instead of per-cwd accumulated state; verified empirically on claude 2.1.299 (transcript `MEMORY.md` mentions drop to 0), and the user-level `~/.claude/CLAUDE.md` still loads because it cannot be per-source suppressed without breaking OAuth auth (`--setting-sources project` → 401, verified) — so that file is kept slim at the source instead |
| `bin/prune-output.sh` | context hygiene |
| `bin/reason.sh` | read-only reasoning one-shots |
| `bin/log-round.sh` | append-only per-round metrics ledger (`audit/metrics.jsonl`) — task, round, maker, verdict, finding-category tags, repeatable lesson ids injected that round, optional cost/duration |
| `bin/audit-log.py` | lookup-only audit trail: `add` writes one task's flow/decision entry verbatim to its own file under `audit/flow/`/`audit/decision/` and regenerates `audit/INDEX.md`, a generated manifest capped at the most recent N entries per type (the only thing `@`-imported into `CLAUDE.md`); `list`/`search`/`show` retrieve full, uncapped history on demand; `migrate` one-time-splits an existing monolithic file into per-task files, verbatim and idempotently; task-id-derived filenames are sanitized against path traversal, matching `claim-ledger.py`'s precedent |
| `bin/caffeinate-guard.sh` | macOS sleep prevention during session execution — single session-scoped guard process, PID identity verification, bounded TTL ceiling, idempotent start/stop |
| `bin/lesson-lookup.py` | retrieves known failure patterns from the lesson store as a retrievable checklist; reads `bin/lessons/**/*.md` with YAML-shaped frontmatter, scores non-E4 lessons via pure-stdlib BM25 ($k_1=1.5, b=0.75$, $3\times$ tag boost), deprioritizes (never excludes) a lesson with `helpful_count == 0` relative to ones with recorded helpful feedback, always includes E4 (proven-core) lessons, outputs the exact header `## Known failure patterns — DO NOT SKIP` with selected lessons as bullets (each carrying a rendered `(helpful X/Y)` success-rate suffix once it has any feedback); falls back to original 4 seed lessons if the store is unavailable. `--task-id` (fail-open) logs selected lesson ids to a `git-common-dir`-anchored injection ledger (`SM_LESSON_LEDGER`, same anchoring rationale as `claim-ledger.py`). `tag --lesson-id <id> --outcome helpful\|harmful` records supervisor-observed feedback via a surgical, atomic frontmatter edit |
| `bin/lessons/` | directory of failure pattern lessons in Markdown with frontmatter (`tags`, `evidence: E4`, `earned-in: seed`, plus optional `helpful_count`/`harmful_count`, defaulting to 0 when absent) |
| `bin/lessons/debugging/` | subdirectory for debugging-related lessons |
| `bin/lessons/testing/` | subdirectory for testing-related lessons |
| `bin/lessons/workflow/` | subdirectory for workflow-related lessons |
| `bin/teardown-check.sh` | advisory post-teardown scan: worktree / `sm/<id>` branch / herdr pane-agent / claim-ledger.py entry for a task-id — exit 0 confirmed clean, 1 present, 3 UNKNOWN; degrades an unreachable herdr check to its own "unknown" line rather than a false "clean", with exit 3 (UNKNOWN/UNVERIFIED), never cleanup success. Explicit `--no-herdr` skips that check for an intentionally headless task. Accepted limitation: the herdr check covers maker agents only, never a leaked checker pane (no task-id-derived pane identity exists in this repo's current herdr integration) |
| `bin/close-out.sh` | mechanical post-integration teardown for one task, from the primary checkout — the SOP teardown step as ONE fail-closed command instead of a manual checklist: verifies the `sm/<task-id>` branch is merged into the integration base (default `origin/main`) and the worktree clean before destroying anything; worktree removed via `herdr worktree remove` (panes close with the workspace) or plain `git worktree remove` fallback, never `--force` over a dirty tree; branch deleted with plain `-d` (refuses unmerged tips); claim released via `claim-ledger.py release --token` and kept open while the branch is unmerged (unmerged work is still owned work); exit 0 = torn down or nothing left, exit 1 = REFUSE listing every failing condition (mirrors `verify-gate.sh` reporting); identical invocation for a supervisor or an operator who took over mid-loop; `--selfcheck` proves merged-teardown, wrong-token-refused, unmerged-kept, dirty-refused paths hermetically in a throwaway fixture repo |
| `bin/pr-review-state.py` | CI review memory in append-only bot comments: selects the LATEST trusted state for the repo+PR (head-SHA ancestry is informational only — `prior_relation` `ancestor`/`rewritten`/`unknown` — since amended PRs never keep ancestors), renders the next versioned comment (maintainer waivers with line-agnostic `SF-...` structural fingerprint continuity for non-security findings, optional `owner_decisions`, effective gate verdict bounded by the strict `verdict.py` result passed as required `--checker-verdict` — a waiver never upgrades `error`/ambiguous; all persisted fields type-validated, context cursor, neutralised untrusted text, state JSON without `<`/`>`), plus `prior-md`, `history`, `next-link` helpers |
| `bin/pr-review-context.py` | builds the untrusted, capped, incremental PR/Jira context file, the read cursor and the verified maintainer waivers (non-author OWNER/MEMBER, unedited, line-start `secondmate:waive F-<id> <reason>`) consumed by `reusable-review.yml` |
| `bin/jira-pass-comment.py` | renders and idempotently posts (urllib, one comment per PR via a comment property) the Jira "automated review passed" comment from review history; run only in the workflow's final, credential-bearing step |
| `bin/sm-gcloud` + `bin/verify-gcloud-identity.sh` | gcloud isolation for `reusable-review.yml` on shared runners (a leftover keyed-SA login from another repo's job must never be used or reachable): per-run private `mktemp -d` `CLOUDSDK_CONFIG` with a random suffix (defeats pre-creation by other OS users and stale same-name dirs) (step `Isolate gcloud configuration`, exported via `GITHUB_ENV`; not job-level env since `runner` is unavailable there), `sm-gcloud` as the only gcloud caller (fails closed unless the dir is absolute, canonical, not a symlink, user-owned and mode 700 and the `.sm-identity-verified` marker is a regular file we own; `env -u` of ambient credential/identity variables), step `Verify gcloud identity` (input `expected-gcloud-account`, passed via step `env:`; fails on mismatch or no reported account), and a final `if: always()` cleanup of the config dir (revoke first, then re-validate device:inode/owner/canonical path before deleting; warns and deletes nothing otherwise) and Bedrock credentials file. Threat model: leftover state and other OS users; a concurrent process of the runner's own OS user is out of scope, so the checks are best-effort guards, not a TOCTOU-proof lock. All secret-reading steps come after isolate+verify. See `docs/REFERENCE.md` "`gcloud` isolation on shared runners" |
| `bin/verify-tools-integrity.sh` + `bin/run-pr-tests.sh` + `bin/install-pig.sh` + `bin/install-ponytail.sh` + `bin/pins/` | hardening of `reusable-review.yml` against its own PR code (F1/F2/F3). The tools are fetched (`secondmate-ref` must be a full 40-hex/64-hex commit SHA or the step exits 2 before fetching; only the legacy input `allow-unpinned-tools-ref: true` accepts a branch, with a `::warning::` that the tools are then mutable and the integrity check only proves self-consistency; then `git fetch --depth 1`, verified HEAD == SHA, clean tree, `go-w`) into a fresh `$RUNNER_TEMP/secondmate-tools-*` dir exported as `SM_TOOLS_DIR`/`SM_TOOLS_SHA`, never into the PR workspace; `verify-tools-integrity.sh` (git HEAD == sha, empty `status --porcelain --ignored`) runs before the reviewer, before render and in the Jira pass-comment step. With input `pr-test-user`, `run-pr-tests.sh` runs the PR's `test-command` as that OS user on a tar copy of the workspace (scrubbed `env -i`, isolation self-test first: metadata server unreachable, tools dir/`RUNNER_TEMP`/workspace not writable; all of the user's processes killed and work dir removed afterwards) and the trusted step computes `status` from its exit code; empty = legacy same-user path with a `::warning::`. With input `staged-credentials-dir` the Jira-context step and `run-supervised-review.sh` read `jira-email`/`jira-api-token`/`bedrock-credentials` from root-owned files (regular, non-empty, non-symlink or fail closed) instead of `sm-gcloud`. `install-pig.sh`/`install-ponytail.sh` replace `curl \| sh`/`npm install`: sha256 / SRI from `bin/pins/` is verified before extraction (links and traversal rejected); all `uses:` are commit-SHA pinned. Inherent residual: with the `pull_request` trigger the PR controls the caller workflow, so a writer can edit `runner`/`secondmate-ref`/`pr-test-user`... and run arbitrary code as the runner OS user; this isolation covers the PR's test code and a prompt-injected checker, not a malicious workflow edit. Owner mitigations: a ruleset "Require workflows to pass" running the review from a protected branch (or a `pull_request_target`-style base-branch workflow), restricted branch pushes + CODEOWNERS on `.github/workflows`, minimal runner secrets. Tests: `tests/test_workflow.py`, `tests/test_pr_hardening_scripts.py`, opt-in container reproduction `tests/test_pr_test_isolation_docker.py` (`SM_DOCKER_TESTS=1`), run in CI by `.github/workflows/tests.yml` (hosted `ubuntu-24.04`, pinned for Python 3.12.10 compatibility, `contents: read`, SHA-pinned actions). See `docs/REFERENCE.md` "Hardened tools, PR-test user, staged credentials and pinned downloads" |
| `bin/build-supervisor-context.py` | assembles the bounded, prioritised supervisor context for `run-supervised-review.sh`: cap in estimated tokens (bytes/3; default, range, flag and env are in `docs/REFERENCE.md`'s "Context caps" table) and the file is ALWAYS <= the cap. Priority (cut from the bottom): diff (file boundaries only) > header+review-context > prior state > matching attestations > trusted comments > overlapping attestations (including base-history co-change partners via `bin/repo-signals.py`) > changed paths > index of all other attestations > unchanged listings; every cut is named in a CONTEXT NOTICE (also in the PR comment) and counted in `context-report.json`. Attestations come ONLY from the base commit tree (`git ls-tree`/`cat-file`; regular blobs with safe names; symlinks/submodules/trees counted, never read). The CI review is one-shot, so pig's multi-turn auto-compaction cannot shrink this prompt and is not relied on. `--base-sha` must be a full hex SHA |
| `bin/repo-signals.py` | deterministic stdlib git hotspot (`loc + churn` rank/percentile), co-change partner (`>= 3` shared commits and ratio `>= 0.40`), and static caller analyzer reading strictly from git commit/tree objects (`100644`/`100755` blobs, `-c core.fsmonitor=false -c core.hooksPath=/dev/null`, `--` before pathspecs) |
| `bin/lesson-curator.py` + `bin/lens-curator.py` | read-only curation-signal advisors over maker lessons (`retire-candidate \| watch \| keep`) and checker lenses (`noisy-candidate \| watch \| keep` across `lens-coverage`, `metrics`, `reviews`, and `--pr-state`, isolating multi-lens untagged findings); zero writes, zero locks, human-owned decisions |
| `bin/rule-table-sync.py` | zero-dependency stdlib `rule-table@1` verifier and SHA-256 sealer (`check`, `seal`, `impact`, `--selfcheck`) for `critical`-tier RBAC/pricing/state tables (`audit/rules/*.table.json`), enforcing `negative_controls`, `source_is_code_only`, and live-failing `known_violation` (`xfail(strict=True)` / `it.fails`) under `O_NOFOLLOW` repo confinement |
| `bin/route-lenses.py` | deterministic specialist checker lens & tier router (`--repo`, `--base`, `--paths`, `--csv`, `--json`, `--selfcheck`), wired into `bin/launch-checker.sh --auto-lenses [--auto-tier] [--write-lenses FILE]` with non-evictable `redteam/*` priority |
| `bin/repo-map.py` | pure-stdlib AST/signature codebase skeleton map (`--repo`, `--focus`, `--max-tokens`, `--cache`, `--json`, `--selfcheck`) cached under `<git-common-dir>/secondmate-repomap/` and wired into `bin/plan-committee.sh` |
| `bin/contract-diff.py` | blob-only hardened `git` breaking-vs-additive contract comparator across OpenAPI/Swagger JSON, Python `BaseModel`/`@dataclass`/public callables/`argparse` flags, and TypeScript exported interfaces/types/functions |
| `bin/diff-mutants.py` | isolated `0700` temp-copy diff-scoped micro-mutant verifier (`--repo`, `--base`, `--test-cmd`, `--max-mutants`, `--timeout`, `--json`, `--selfcheck`) — never mutates `--repo` in place |
| `bin/browser-guard.js` + `bin/live-verify-guard.py` | CSP-safe, zero-`eval` write-blocking & fault-injection preload script and config validator/renderer for Playwright/CDP live verification |
| `bin/distill-lessons.py` | read-only recurring defect miner over `audit/reviews/*.json` and `audit/decision/*.md` staging `lesson-lookup.py mint`-compatible candidate drafts outside `bin/lessons/` + `V1036.003` lint/Semgrep promotion hints |
| `bin/os-sandbox.sh` | defense-in-depth Seatbelt `sandbox-exec` / Linux `bwrap` kernel write-confinement wrapper around `<wt>` protecting `<git-common-dir>/{hooks,config,info}`, `<wt>/.git`, and `~/.secondmate-markers` (with opt-in `SM_OS_SANDBOX=1` check in `bin/doctor.sh`) |
| `bin/install-funes.sh` + `bin/install-trufflehog.sh` + `bin/audit-to-funes.py` + `bin/auto-sync-memory.py` + `bin/sync-memory.sh` | tri-state (`SM_FUNES_MEMORY`: `1` = force on, `0` = hard off, unset = auto-enabled in checkouts whose `origin` is trusted in `$FUNES_HOME/config.toml` `[repo_remotes]`; invalid values fail closed exit 2 in CLI mode) team memory integration with `eshwarvijay/funes` (GCS `gs://` fork). `install-funes.sh` and `install-trufflehog.sh` follow `install-pig.sh`'s fail-closed SHA-256-pinned contract (`bin/pins/funes-<V>.sha256`, `bin/pins/trufflehog-<V>.sha256`, private `0700` staging copy before hashing, hash verified strictly before `chmod +x` or `--version` / `config --help`) and are wired into `bin/doctor.sh` alongside `funes auto-sync` and Antigravity (`agy`) plugin staleness checks. `audit-to-funes.py` (stdlib-only) converts `audit/{decision,flow,reviews,events}` from reviewed git blobs (`git cat-file --batch`) into strict `format: 1` `.funes.jsonl` with content-addressed deterministic IDs, UTC `event_id` timestamps, non-`user` roles, and symlink/FIFO/size-cap refusal; `auto-sync-memory.py` runs `<20ms` pure-Python Layer-0 trust/diff prechecks from `SessionStart`/`Stop`/`SubagentStop` hooks and `hold.py`/`close-out.sh`/`handover.py` boundaries and detaches a coalescing single-flight `--worker` running `funes push --current-repo --if-ahead --probe-timeout-ms 2500`; `sync-memory.sh` provides synchronous foreground sync + `--status` |
| `bin/handover.py` + `bin/preserve-worktree-traces.py` + `bin/init-repo-funes.sh` | governed cross-teammate session handover (`list`, `claim`, `verify`, `prepare-and-verify`, `activate`, `status`, `complete`, `release`, `--selfcheck`) across plain coding-agent sessions (Mode A) and multi-session Secondmate task clusters (Mode B). Resolves trusted per-repo remotes via `init-repo-funes.sh --check` (comparing `.funes.toml` against canonicalized `[repo_remotes]` values to surface `OVERRIDDEN:<local_uri>` mismatches and failing closed `exit 3` on offline degradation), folds `secondmate-handover` turns + single-line `audit/events/handover/<eid>--<slug>.json` records in `(event_id, turn_uuid)` order with post-push arbitration and `--reassign --reason` override, preserves `is_error: true` on failed `claude`/`pi`/`agy` tool results (supporting `--keep-live-cwd` for live mid-session worktree harvests), extracts post-commit unpushed edits read-only without mutating `<repo>`, runs optional `--test-cmd` in an ephemeral detached `$TMPDIR` worktree, and gates `activate` on an answered `hold.py` verification record (`approve-handover`) scoped outside `<repo>/decisions.jsonl` |

Everything is parameterized via `SM_*` env vars, so the maker and checker models are swappable per environment.
