# Secondmate across separate clones

This is an opt-in workflow, not a new service stack. Keep native execution/Herdr,
isolated makers, different-family checkers, exact-commit verification, and a genuine
human hold. GitHub owns cross-clone integration; local ledgers remain local.

## Enable only after preparing the repository

1. Deploy an independent application-test workflow for `pull_request` and
   `merge_group: checks_requested`. Test `github.sha` (the combined candidate),
   not the PR head or a locally attested SHA. Attestations may skip duplicate
   model review, never these tests. Prepare UI/install gates similarly: required
   checks must report on every PR and queue candidate, without trigger path holes.
2. An owner requires those proven checks and a GitHub merge queue on the integration
   branch. Use **MERGE**, not squash/rebase, to preserve reviewed-SHA ancestry.
   Begin with one PR per merge group. Do not bypass protection, auto-answer an
   approval, or treat strict/up-to-date settings without required checks as a gate.
3. Upgrade every participating installation and migrate the workflow together. Export
   the following for the supervisor **and all children**, in every clone:

   ```sh
   export SM_TEAM_MODE=1 SM_MERGE_VIA_PR=1 SM_MERGE_QUEUE=1
   ```

   Team mode refuses direct integration and cannot provision the remote queue.
   If it is not ready, stop and ask the owner; never quietly disable team mode.
4. Before starting a task, assign/claim its existing Jira/GitHub issue and declare
   file/module scope, dependencies and a draft-PR link. Coordinate overlapping
   refactors rather than racing them. A read-only PR-overlap report is advisory;
   an unavailable query is unknown, not proof of no other owner. A local claim
   ledger does not coordinate other laptops.
5. Give each run a unique ticket/owner/run task ID. Explicitly pass its allowed paths
   to the scope/gate check. Unexpected additions, deletions, renames and untracked
   files require a scope decision and appropriate review, not incidental cleanup.

The repository's own contribution rules still apply. Where they reserve settings
changes for the owner, implementing queue-capable code does not authorize changing
those settings.

## What becomes immutable

Legacy `audit/metrics.jsonl`, `audit/merge-ledger.jsonl`,
`audit/lens-coverage.jsonl`, `decisions.jsonl`, generated `audit/INDEX.md`, and plugin
lesson Markdown counters are shared-file hotspots. Two clones can conflict or both
increment a counter from 8 to 9 and silently lose an observation. Filesystem locks
and Git line appends do not make those operations distributed.

Team-mode writers instead create unique JSON records under `audit/events/<kind>/`.
They must not overwrite an event or fall back to legacy appends on error. Readers
combine frozen legacy history with new events. The generated index is an ignored
local `.secondmate/` view; history is queried on demand through
`audit-log.py list|search|show`, not imported wholesale into each context.
Per-task flow/decision/review files remain durable, so use unique task IDs for them.

Migration is deliberately non-destructive:

- Commit/preserve existing history through the normal approved PR process first.
- Freeze legacy aggregates and the tracked index; do not delete their history.
- Default instructions may retain the bounded `@audit/INDEX.md` import for legacy
  compatibility. In team mode it is only a frozen historical baseline, never
  current approval or ownership evidence. A deliberate project migration may
  remove that import and use event queries or an explicitly generated ignored
  local view instead. Never auto-import that generated local view.
- Confirm `.secondmate/` and lock/temp files are ignored. `.gitignore` does **not**
  untrack a file; do not claim otherwise or issue bulk removal commands.
- Turn on team mode in **all** writers together. A forgotten legacy session can
  still edit the shared files. Do not mix the modes indefinitely.
- Version unique durable events through PRs. Runtime claim/progress state and
  unfinished hold state are not automatically an authoritative cross-machine store.
  Preserve the existing hold ID/task/SHA binding when resuming integration.

The post-merge SUCCESS event cannot travel in the PR that has already merged.
It remains for the next approved audit/task PR. Team mode refuses `--audit-followup`:
a separate audit PR needs its own reviewed SHA and answered human hold.
Do not directly push main merely to record bookkeeping.

## Completion, integration, and cleanup are different evidence

**Maker complete:** committed HEAD is the exact intended review target; worktree
and index are clean; task diff is nonempty; no merge/rebase/cherry-pick is in
progress; changed paths fit the agreed scope. A `DONE` string, idle agent, failed
`git status`, or stale test log does not establish any of these facts.

**Approved:** the existing answered human hold binds to the reviewed task SHA.
Queue testing does not extend approval to fresh task edits. Actual conflict
resolution must return through the appropriate review/approval steps. Being behind
main without changing task code is not itself a reason to continually rebase.

**Integrated:** the remote PR is observed MERGED with the expected head/base and
merge commit. Queue acceptance is not merge completion. Pending/timeout leaves the
PR and resources intact, with an explicit unresolved result; it may still merge
server-side after the client exits. Resume/inspect the same PR instead of starting
a replacement. Only after confirmed merge should local synchronization, branch
cleanup, a SUCCESS record, and `SM_DONE_MERGED` occur. A local lock protects that
clone's work only; the server queue serializes integration across colleagues.

**Cleaned up:** required Git/worktree, Herdr pane/agent, and local-claim queries
establish ABSENT. PRESENT means more work remains; UNKNOWN/error means the query
did not establish the answer. Neither permits declaring success. Query failures
must not be interpreted as empty lists. Use exact recorded task/pane ownership,
never a substring such as `task-1` matching `task-10`; do not kill unrelated panes
or infer ownership from a vague label. Avoid starting/using a live stack merely
to make a local unit test pass.

## Exact local safety contracts

- Pass repeatable `--allow PATTERN` to both the gate and sequencer, or export newline
  `SM_ALLOWED_PATHS`; explicit flags override the environment. Team mode requires scope.
  The gate checks authored changes from `merge-base(base, HEAD)`, so upstream-only
  additions do not become task drift. Standalone `scope-drift.py --base` compares endpoints.
- Team approval remains exact-SHA even if legacy `SM_HOLD_DELTA_EQUIVALENCE=1`
  is inherited. Queue testing advances the combined candidate, not approval of new task edits.
- Team bookkeeping exemptions are object-backed: `ledger-lock.py verify-new-delta
  --repo R --base B --head H` allows only newly added regular non-executable blobs
  under event, flow/decision Markdown, and review JSON paths. Event blobs must have
  matching metadata; narrative/review contents are not validated by this exemption.
  Rewrites/deletes/symlinks/gitlinks and frozen
  aggregate changes need normal review. Direct aggregate appends are refused.
- Corrupt, conflicting, unreadable, invalid-UTF-8 or broken-symlink history is UNKNOWN,
  not absence. `claim-ledger.py status --json` returns strict full ownership evidence
  without release tokens, even when invoked outside team mode.
- Already-merged PR resumption proves the pinned two-parent reviewed-work structure
  and clean tree against the observed merge’s pre-integration base, not a current
  base that already contains that PR. Extra unreviewed work refuses completion.
  Failed body generation/PR creation retains the pushed branch for inspection.
- Observed merge alone is insufficient for local SUCCESS: fresh fetched-base ancestry,
  reviewed-head ancestry, remote-ref inspection, synchronization and evidence recording
  must also succeed. Remote deletion uses an exact expected-head deletion lease, never
  a forced ref update; concurrent movement must retain the branch/resources.
- Team SUCCESS event-write failure exits 9 without reporting completion. A PR may already
  be merged remotely; report that partial state rather than retrying integration blindly.
- Team `close-out.sh` uses the evidence engine with explicit `--backend git` or `herdr`.
  A failed/malformed Herdr query never enables Git fallback. Invalid mode refuses before
  writes, fetches or legacy cleanup.

## Curate lessons, don't mint rules from every complaint

Feedback should identify a task, injected lesson, outcome, and concrete audit
reference/observation. Team mode records separate feedback events rather than
editing the plugin's Markdown. Aggregate counts have a legacy baseline and must
not count the same event twice.

For a new lesson, ask:

1. Did the behavior actually recur in independent tasks? Cite the relevant audits
   and committed/test evidence. A repeated checker assertion is not independent
   corroboration if it repeats the same false assumption.
2. Is it a general failure pattern with a narrow, actionable prevention rule?
   Distinguish infrastructure failures, false positives and one-off preferences.
3. Why didn't an existing deterministic guard or lesson prevent it? Prefer a
   test/guard for mechanical conditions; don't add more prose to compensate for
   a missing committed-state check.
4. What counterexample or cost could make this rule harmful? Keep scope literal,
   preserving the existing evidence and harmful-feedback signal.

Record a proposal and supporting evidence for human review. Adoption is explicit;
no automatic lesson minting, promotion or rule injection from raw checker output
or a count threshold. It is fine for an audit to yield no lesson.

## Validation and limits

Local tests should exercise real writers/readers and Git repositories, not just a
copy of the expected implementation:

- Ten clones from one base each write event records and merge them: no generated
  index/aggregate/counter conflicts and all events survive. Mixed legacy/event
  reads and duplicate IDs must be covered.
- Completion rejects dirty/untracked makers, stale SHAs, empty task diffs and
  in-progress Git operations. Git/API/Herdr failures return unknown/refusal.
- Scope includes deletions, rename endpoints and untracked files; overlapping
  PR reports never claim to be cross-clone locks.
- A mocked queue exercises missing queue, non-MERGE policy, moved head, pending,
  timeout, ejection and observed merge. Pending never produces SUCCESS.
- Feedback/proposals preserve provenance and require human adoption; no plugin
  counter changes occur in team mode.

Then run owner-authorized GitHub acceptance: two PRs that pass separately but
fail when combined (the EAD-2391/EAD-2394 failure class), a new main commit while
another PR waits, and ten colleagues' independent changes. The combined failure
must leave main unchanged. Queue timeouts must preserve enough evidence to resume.
Mocked tests and conflict-free event merges do not prove live branch enforcement,
runner capacity, semantic conflict resolution, or ten-laptop performance.

No Docker migration, distributed lock service, automatic task termination, or
unbounded model-review spending is introduced here.
