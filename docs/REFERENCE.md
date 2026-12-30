# secondmate Technical Reference

Complete reference for `secondmate` (`v0.1.64`): slash commands, skills, hooks, `bin/*` CLI tools, specialist review lenses, tier model resolution, `SM_*` environment variables, context caps, the reusable GitHub Actions PR review workflow, and selfcheck verification.

For the high-level overview and quick start, see [`README.md`](../README.md). For design rationale, stage guarantees, and state machines, see [`docs/ARCHITECTURE.md`](ARCHITECTURE.md).

## Table of contents

- [Slash commands (`commands/*.md`)](#slash-commands)
- [What's inside (`skills/`, `hooks/`, `bin/*`)](#whats-inside)
- [Scope-guard heuristic limitations & kernel sandbox](#scope-guard-heuristic-limitations--kernel-sandbox)
- [Specialized review lenses (`bin/lenses/*`)](#specialized-review-lenses)
- [GitHub Actions PR reviewer (`reusable-review.yml`)](#github-actions-pr-reviewer)
  - [Hardened tools, PR-test user, staged credentials and pinned downloads](#hardened-tools-pr-test-user-staged-credentials-and-pinned-downloads)
  - [Bumping pinned downloads (`bin/pins/`)](#bumping-pinned-downloads)
  - [`gcloud` isolation on shared runners](#gcloud-isolation-on-shared-runners)
  - [Incremental context, waivers, Jira pass comment & Context caps](#incremental-context-waivers-and-jira-pass-comment)
- [Model tiers (`bin/models.py`)](#model-tiers)
- [Configuration (`SM_*` environment variables)](#configuration)
- [Companions & manual install / selfcheck verification](#companions--manual-install--selfcheck-verification)

---

## Slash commands

| Command | Source | What it does |
|---|---|---|
| `/loop-task <goal>` | `commands/loop-task.md` | Run a change end-to-end through the adaptive maker/checker loop, `verify-gate.sh`, and a SHA-bound human hold |
| `/secondmate-reason <question>` | `commands/secondmate-reason.md` | Ask a read-only, tool-free reasoning model (`bin/reason.sh`) for root-cause analysis, plan review, or a pre-mortem |
| `/secondmate-handover [args]` | `commands/secondmate-handover.md` | Discover, claim, verify behind a mandatory `hold.py` human gate, and resume cross-teammate sessions via `funes` |
| `/secondmate-verify <args>` | `commands/secondmate-verify.md` | Run the standalone exact-SHA `bin/verify-gate.sh` pre-integration check on a maker worktree |
| `/secondmate-doctor` | `commands/secondmate-doctor.md` | Auto-detect and install companions (`pi`, `herdr`, `ponytail`, `adhd`, `funes`, `trufflehog`) and heal config/skill drift |

## What's inside

| Component | What it does |
|---|---|
| `secondmate` skill | Adaptive supervisor SOP (`skills/secondmate/SKILL.md`): composable 8-preset control plane (`surgical`, `repro-first`, `spike`, `audit-only`, `standard`, `codemod`, `hotfix`, `critical`) → optional `plan-of-3` / `full` plan-committee → isolated spawn → `gate-kernel.py` post-diff floor → cross-model check → verify-gate → SHA-bound hold → integrate |
| `secondmate-handover` skill | Governed cross-teammate session & task handover SOP across `claude`, `pi`, and `agy` (`list` → `prepare-and-verify` → mandatory `hold.py` human verification gate → `activate` → resume exact Secondmate stage → `complete` / `release`) |
| `secondmate-dispatch` skill | External OS-process dispatcher contract (`skills/secondmate-dispatch/SKILL.md`) for schedulers/daemons outside Claude Code spawning isolated `claude -p` sub-supervisors and polling disk state |
| `drift-report` skill | Read-only, on-demand check of this repo's own `README.md`, `docs/REFERENCE.md`, `docs/ARCHITECTURE.md`, and `skills/secondmate/SKILL.md` against its own `bin/` scripts (flags, defaults, selfcheck forms) — catches doc drift before `git push`; reports only, never wired into the SOP loop |
| `bin/session-activate.sh` (SessionStart hook) | Emits the standing supervisor invariants (`SECONDMATE ACTIVE`, role separation, solo/batch N=10 dispatch contract, `herdr` vs headless spawn rules) as a session-start reminder; `--selfcheck` |
| `bin/session-holds.sh` (SessionStart hook) | Surfaces durable open single-task and consolidated batch decisions from `SM_HOLD_LEDGER` (`./decisions.jsonl`) at session start so restarts never drop a pending human gate; silent when empty; `--selfcheck` |
| `bin/session-staleness.sh` (SessionStart hook) | Surfaces `bin/doctor.sh`'s secondmate plugin staleness check (`doctor.sh --staleness-json`) at session start; advisory only, silent when `ok`, always exits 0; `--selfcheck` |
| `bin/plan-committee.sh` | `--mode full` (6 parallel pi planners) or `--mode plan-of-3` (3 orthogonal read-only lenses shuffled into blind `Candidate 1..3` labels + blind Judge synthesis with `hybrid_grafts`), resolved via `models.py resolve-slot`; injects a bounded, nonce-fenced codebase skeleton from `bin/repo-map.py` (`--repo-map` / `--no-repo-map`) so `--no-tools` planners see real repository structure; fast-fails `<2s` on fatal provider cutoffs (`committee-output.py` exit `3`) without retry storms; JSON-validates output, retries malformed responses once, and refuses to overwrite another task's planning directory; `--selfcheck` |
| `bin/repo-map.py` | Pure-stdlib AST/signature codebase skeleton map (`--repo`, `--focus`, `--max-tokens 4000`, `--cache`, `--json`, `--selfcheck`): strips function bodies across Python, TypeScript/JS, Go, Rust, Bash, and Terraform, ranks files by cross-file symbol references + `--focus` neighborhood boost within a strict `ceil(bytes/3)` budget, and caches by git HEAD tree SHA under `<git-common-dir>/secondmate-repomap/` |
| `bin/committee-output.py` | Extracts final planner prose from pi's JSON event stream, classifies fatal provider errors (exit `3`) vs transient throttles (exit `4`) vs malformed tool-call output (exit `1`), and supports blind `plan-of-3` candidate shuffling + `hybrid_grafts` validation; `--selfcheck` |
| `bin/gate-kernel.py` | Outside-worktree (`<git-common-dir>/secondmate-state/<task-id>/`, `0700`/`0600`, `O_NOFOLLOW`) post-condition diff risk escalator (`verify-diff` inspecting `120000` symlinks, `- -` binaries, Andon-style net hunk sink growth, `intent-drift`, and Python AST `slop`), `verify-inherited` takeover reconciler, `SM_AGENT_ROLE` child-session fence (`check-role`), and post-LGTM `freeze`/`reopen`/`check-freeze` guard; `--selfcheck` |
| `bin/worker-loop-guard.py` | 5-layer deterministic worker tool-call loop detector (`burst_cap`, `canonical_repeat`, `per_op_budget`, label-stripped `0.1`-rounded `A-B-A-B` stale-call hash detector with `novel_results` epoch, and number-masked `tool_error_streak` injecting `[Repeated failure]` guidance at strike 3); `--selfcheck` |
| `bin/loop-controller.py` | Multi-round trajectory arbitrator & negative-memory ledger (`ESTABLISHED` tool-proven facts, `KNOWN FALSE` refuted hypotheses, `Already tried`): detects Round-2+ `tree_sha` and stdin `git patch-id --stable` `A->B->A` oscillation, Verify-No-Diff, and Fix-Scope Churn; enforces strict 1-to-1 lineage (root-file `Makefile:10` safe) for 1-shot de-anchored `+1`-tier `PERMIT_ROUND_4_CLEANUP`; routes `diagnose-escape` to Path E3a Non-Relaxing Andon Hold or `prepare-pivot` Path E3b forward clean-slate commit (`git read-tree --empty && git read-tree <base-sha>`); `--selfcheck` |
| `bin/eval-bench.py` | 3-tier behavioral eval & benchmark harness (`tests/eval_corpus/`): `--offline` (`<5s`, `$0` deterministic replay across 20 cases), `--live` (8 seeded defects + 4 benign controls enforcing `R1`, reporting `PROVIDER_UNAVAILABLE` exit `3` honestly when cut off), and `scorecard` (`$0` passive `asset_pin_sha256` + historical precision/escape telemetry); `--selfcheck` |
| `bin/scope-guard.py` (PreToolUse hook) | Confines a **marked maker session** to its own worktree — denies Bash/Read/Edit/Write/NotebookEdit outside it, enforces `SM_AGENT_ROLE` child-session fences, blocks credential-store commands (Keychain, `gh auth`, incl. wrapped in `sh -c`/`eval`), and catches common Bash evasions (shell-var indirection, inline `python3 -c`/`node -e`, pipelines ending in a shell interpreter); recognizes literal patterns only — see the limitation callout below; no-op for the supervisor's primary checkout; `selfcheck` |
| `bin/scope-guard-extension.ts` + `bin/scope-guard-selfcheck.sh` | **pi extension equivalent** of `scope-guard.py` (`tool_call` event) + doc/command registration & live worktree verification script (`docs/SCOPE-GUARD-PI.md`); activated by the same `mark-maker.sh` convention; same heuristic limitations apply |
| `bin/mark-maker.sh` | Shared helper every maker-launch site calls to drop the scope-guard marker **outside** the worktree, keyed by the worktree's realpath; refuses to mark anything except an isolated linked worktree (never the primary checkout); `--selfcheck` |
| `bin/os-sandbox.sh` | Defense-in-depth OS-kernel filesystem write-confinement wrapper (`--worktree <wt> [--allow-path <dir>...] [--allow-git-commit] [--deny-net] [--require-sandbox \| --best-effort] -- <cmd>`, `--probe`, `--selfcheck`) using macOS `sandbox-exec` (`-D` parameterized SBPL) or Linux `bwrap` to block writes outside `<wt>` and `/tmp` while write-protecting `<git-common-dir>/{hooks,config,info}`, `<wt>/.git`, and `~/.secondmate-markers` |
| `bin/hold.py` | Durable human-gate decisions (`hold` / `answer` / `open` / `next` / `check-merge` / `selfcheck`); optional `--sha` binds a decision to the exact commit reviewed; every `answer` requires `--token TOK` (deterministic hash of immutable hold fields printed by `hold`/`open`/`next`, never echoed on mismatch). `--entries-file PATH` opens a consolidated batch hold (up to 10 entries) validated directly via `bin/verdict.py`'s authoritative contract and answered structurally via `--approve "id,id" --reject "id,id"`. `check-merge --id ID --sha SHA --task T` is the read-only merge authorization used by `merge-sequencer.sh --via-pr` (legacy `SM_HOLD_DELTA_EQUIVALENCE=1` optionally accepts delta-equivalent tips adding only clean base merges and ledger commits, logging `hold_reused`; ignored in team mode) |
| `bin/hold-watch.sh` | Detection-only polling watchdog over `hold.py open` (`--interval`, default 30; `--timeout`, default 1800; exact `--task` match): prints the first matching hold block verbatim (exit 0) or `NO-HOLD:` on timeout (exit 3), self-heals backgrounded SIGINT disposition, and never mutates or locks the ledger; `--selfcheck` |
| `bin/claim-ledger.py` | Atomic `git-common-dir`-anchored task-id claims (`claim`, `release --token`, `steal --reason`, `token --task-id`, `heartbeat`, `reap --stale-after [--json]`, `conflicts`, `status [--json]`, `selfcheck`) for concurrent sub-agent-supervisors; optional `--scope KIND:KEY=OPERATION` and `--intents "target:op,..."` emit advisory overlap warnings without blocking `token=` output |
| `bin/verify-gate.sh` | Pre-integration gate: clean tree/index, no unfinished Git operation, nonempty diff, exact `--checked-sha`, optional `--verdict-file` (proving a `pass` checker envelope before `--test`), optional `--freeze-task` (post-LGTM review-freeze), credential-scrubbed `--test` subshell (`GH_TOKEN`, `GITHUB_TOKEN`, `AWS_*`, `*_API_KEY`, `*_TOKEN`, `*_SECRET`, `SSH_AUTH_SOCK`, `GIT_ASKPASS` stripped), `SM_AGENT_ROLE` child-session guard, and repeatable `--allow PATTERN` (or newline `SM_ALLOWED_PATHS`); team mode requires declared scope measured from merge base; `--selfcheck` |
| `bin/scope-drift.py` | Read-only declared-scope endpoint report: `--worktree PATH --base REF --allow PATTERN` (repeatable; optional `--json`); enumerates nested untracked files, validates glob classes, and refuses Git query errors; `selfcheck` |
| `bin/scope-overlap.py` | Read-only cross-clone open-PR scope comparator (`--repo OWNER/REPO --scope KIND:KEY=OP`, `--exclude-pr N`, `--limit N`, `--json`); surfaces undeclared/invalid scopes, returns UNKNOWN (exit 3) on failed/truncated queries, and refuses invalid team mode before querying GitHub |
| `bin/merge-sequencer.sh` | Serializes and gates merges from linked worktrees (`--direct`, `--via-pr`, `--preflight-only`, `--selfcheck`): re-runs `verify-gate.sh` inside a repo-anchored lock, verifies `--branch` matches `--checked-sha`, enforces answered SHA-bound `hold.py check-merge` in PR mode, distinguishes `MERGE_CONFLICT` vs policy `MERGE_REJECTED`, and in `SM_TEAM_MODE=1` requires `--via-pr`, declared `--allow` scope, and GitHub MERGE queue observation via `merge-queue.py` with immutable `audit/events/merge/` records |
| `bin/merge-queue.py` | `discover --repo DIR --base BRANCH` validates remote GitHub MERGE-queue policy; `merge --repo DIR --base BRANCH --pr N --head SHA [--timeout S] [--interval S] [--grace S]` enqueues the exact head and observes merge (`0` observed `MERGED`, `9` unknown, `10` ejected/failed/closed, `11` timeout, `12` refused, `2` usage) |
| `bin/models.py` | Tier-aware model resolver (`resolve`, `resolve-slot --kind planner\|reason`, `check-fallback`, `ponytail-level`, `show`, `--selfcheck`) backed by `SM_MODELS_CONFIG` (`--model` flag > `SM_*_MODEL` env > tier config); enforces `R1` (maker/checker family diversity, no override) and `R2` (`critical` tier requires a frontier checker unless `--allow-light-checker --reason` is given and logged to `SM_MODEL_OVERRIDE_LOG`) |
| `bin/models.example.json` | Placeholder tier model config — copy to `~/.config/secondmate/models.json` and fill in your account's inference-profile ARNs (never stored in repository code) |
| `bin/launch-checker.sh` | Edit-locked (`--exclude-tools edit,write`) cross-model checker launcher: supports `--tier {critical,normal,light}` (default `normal`), `--auto-lenses [--auto-tier] [--write-lenses FILE]`, `--scoped-rereview --fix-base <sha>`, `--artifact <file>` (zero-diff research/audit verification via `bin/checker-research-prompt.md`), and `--raw-spec FILE` / `--raw-spec-text TEXT` (`AC-1..AC-N` requirement cross-check); streams pi `--mode json` via `checker-progress.py`, sets `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, and refuses passthrough `--model`/`--provider` after `--` unless `--allow-model-override --reason TEXT` is logged to `SM_MODEL_OVERRIDE_LOG`; `--selfcheck` |
| `bin/route-lenses.py` | Deterministic specialist lens & tier router (`--repo`, `--base`, `--paths`, `--csv`, `--json`, `--selfcheck`) mapping changed paths, diff hunks, and `repo-signals.py` hotspots to deduplicated `bin/lenses/*/*.md` IDs (with non-evictable `redteam/*` priority) and recommended `light \| normal \| critical` tiers |
| `bin/verdict.py` | Parses the checker's `{verdict}` JSON envelope → exit `0` pass / `1` fail / `2` error·refused·ambiguous; `--lenses <list>` verifies lens coverage; `--owner-decisions` emits spec-silent human escalation items; enforces `file:line` or `[NOLOC]` findings validation, per-side diff `QuoteGrounder`, and incomplete-cutoff guards; `selfcheck` |
| `bin/review-attestation.py` | Creates (`create`) and validates (`validate [--strict-lenses]`) git-versioned `audit/reviews/<jira-key>--<task>.json` records from passing checker rounds (exact base/checked SHAs, checker identity, per-round findings/diagnostics/`lens_coverage`, tests); requires non-empty known `lens_coverage` on `create` unless `--allow-empty-lenses`; atomic write under `audit/INDEX.md.lock`; `selfcheck` |
| `bin/pr-review-state.py` | Selects the latest trusted bot review state for a repo+PR (`prior_relation` = `ancestor`/`rewritten`/`unknown`) and renders append-only versioned PR comments with maintainer waivers (`F-...` + line-shift-resilient `SF-...` structural fingerprints for non-security findings), `owner_decisions`, context cursor, and HTML/JSON neutralization. Subcommands: `select`, `render` (`--checker-verdict` required, fail-closed), `prior-md`, `history`, `next-link` |
| `bin/pr-review-context.py` | Builds untrusted capped PR + Jira review context (`build`) with incremental read cursor and verified human OWNER/MEMBER/COLLABORATOR maintainer waivers; `selfcheck` |
| `bin/jira-pass-comment.py` | Renders (`render`, exit 3 unless final state is `pass`) and idempotently posts (`post`, stdlib `urllib`, one comment per PR via comment property) a concise Jira "automated review passed" note; never transitions issues; `selfcheck` |
| `bin/run-supervised-review.sh` + `bin/supervisor-review.py` | Orchestrates the CI `Supervisor -> Checker -> Supervisor` PR review pass from `$SM_TOOLS_DIR` outside the PR workspace, enforcing mandatory domain lenses (including `qa/test-reality` on code/test diffs) and validating structured supervisor JSON envelopes (`plan`, `triage`) |
| `bin/sm-gcloud` + `bin/verify-gcloud-identity.sh` | Isolated `gcloud` wrapper and identity verifier for `reusable-review.yml`: requires a canonical, non-symlink, user-owned `0700` `CLOUDSDK_CONFIG` with `.sm-identity-verified`, strips ambient credential env vars (`env -u`), and enforces `EXPECTED_GCLOUD_ACCOUNT` when configured |
| `bin/verify-tools-integrity.sh` | Fails closed (exit 1) unless `$SM_TOOLS_DIR` is a clean git checkout at exact `$SM_TOOLS_SHA` (`git status --porcelain --ignored` empty, ignoring `.git/config` hooks/fsmonitor); `--selfcheck` |
| `bin/run-pr-tests.sh` | Runs a PR's `--test` command as an unprivileged OS user (`sudo -n -u U`) on a `tar` copy of the workspace (`symlinks` preserved, never dereferenced) in a scrubbed `env -i` environment after passing metadata-server (`169.254.169.254:80`) and write-isolation self-tests, then reaps all processes of `U`; `--selfcheck` |
| `bin/install-pig.sh` | Installs SHA-256-pinned `PiG` (`bin/pins/pig-<V>.sha256`) over TLS 1.2+, verifying archive digest before extracting only regular `pig` binary; `--selfcheck` |
| `bin/install-ponytail.sh` | Installs SHA-512 SRI-pinned `opencode-ponytail` (`bin/pins/ponytail-<V>.integrity`) via `tar` with zero `npm` lifecycle script execution; `--selfcheck` |
| `bin/install-funes.sh` | Installs SHA-256-pinned `eshwarvijay/funes` (`bin/pins/funes-<V>.sha256`, `arm64-apple-darwin`, `x86_64-linux`, `aarch64-linux`), hashing inside a private `0700` staging directory strictly before `chmod +x` or execution; `--selfcheck` |
| `bin/install-trufflehog.sh` | Installs SHA-256-pinned `trufflesecurity/trufflehog` (`bin/pins/trufflehog-<V>.sha256`, `{darwin,linux}_{amd64,arm64}`) verified before extraction/execution; `--selfcheck` |
| `bin/pins/` | Reviewed cryptographic pin manifests (`pig-0.7.0.sha256`, `ponytail-4.7.3.integrity`, `trufflehog-3.101.0.sha256`, `funes-1.17.0.sha256`) bound to the SHA-pinned tools checkout |
| `bin/init-repo-funes.sh` | Declarative per-repository `.funes.toml` (`[memory] remote = "gs://..." \| "hf://..."`) validator, writer, and TOFU trust helper (`--remote`, `--trust-existing --expected-remote`, `--check`, `--validate-remote`), surfacing `OVERRIDDEN:<local_uri>` on mismatch with `[repo_remotes]` and rejecting symlinks or privileged sections; `--selfcheck` |
| `bin/audit-to-funes.py` | Stdlib-only converter turning reviewed git blobs across `audit/{decision,flow,reviews,events}` (`git cat-file --batch`, `--source git`) into deterministic `format: 1` `.funes.jsonl` turns with content-addressed IDs and non-`user` roles; `selfcheck` |
| `bin/preserve-worktree-traces.py` | Lock-free (`<100ms`, stdlib-only) worktree transcript preserver for `claude`, `pi`, and `agy` wired into `close-out.sh`, `close-out-evidence.py`, and live `auto-sync-memory.py` harvests (`--keep-live-cwd` or pre-teardown spool rewrite + `funes config record-worktree`); `selfcheck` |
| `bin/auto-sync-memory.py` | Non-blocking background Funes memory coordinator (`--hook <claude-session-start\|claude-stop\|agy>`, `--trigger <hold\|close-out\|handover> [--flush-now]`, `--worker`, `--status [--json]`, `--selfcheck`) wired into `hooks/hooks.json` (`SessionStart`, `Stop`, `SubagentStop`), `hold.py`, `close-out.sh`, `close-out-evidence.py`, and `handover.py`: `<20ms` Layer-0 `os.lstat` TOFU + credential + diff precheck, `setsid` detachment, single-flight repo lock, `20s`/`120s` coalescing with `dirty_gen`/`synced_gen` trailing passes, `funes push --current-repo --if-ahead --probe-timeout-ms 2500`, and `<256 KiB` `0600` token-scrubbed logs |
| `bin/sync-memory.sh` | Foreground sync & status helper (`--status [--json]`, `--local-only`, `--audit-only`, `--yes`, `--force`; tri-state `SM_FUNES_MEMORY`) harvesting live worktrees, staging audit turns, indexing preserved traces + agent spools, pushing `--current-repo`, and printing a Sync & Attribution Receipt |
| `bin/handover.py` | Governed cross-teammate session handover CLI (`list`, `claim`, `verify`, `prepare-and-verify`, `activate`, `status`, `complete`, `release`, `--selfcheck`) across plain sessions (Mode A) and Secondmate task clusters (Mode B) over `funes` v1.17.0 / author-attributed v1.19.0+; coordinates live `active_owner` claims with post-push race arbitration, builds read-only `HANDOVER_VERIFICATION.md` + `unpushed-edits.md` bundles (with optional detached `$TMPDIR` `--test-cmd`), and enforces a SHA+bundle-bound `hold.py` human gate before `activate` |
| `bin/build-supervisor-context.py` | Assembles bounded, prioritized CI supervisor context (`build`, `--base-sha` full hex SHA; cap in estimated tokens `ceil(bytes/3)` — default/range/flag/env in the **Context caps** table; `selfcheck`). Priority: full diff (file boundaries) > header + review-context > prior state > key-matching attestations > trusted comments > path/co-change overlapping attestations > changed paths > remaining attestation index > unchanged comment IDs. Reads `audit/reviews/*.json` strictly from `--base-sha` git tree objects (never PR checkout), rejecting symlinks/submodules |
| `bin/repo-signals.py` | Deterministic stdlib git radar (`--repo`, `--paths`, `--base-sha`, `--max-commits 500`, `--json`, `--selfcheck`) computing LOC+churn `hotspots` (`is_top_5pct`), historical `cochange` partners (`>= 3` co-commits, ratio `>= 0.40`), and static symbol `callers` strictly from git objects |
| `bin/rule-table-sync.py` | Zero-dependency stdlib verifier and SHA-256 sealer (`check`, `seal`, `impact`, `--selfcheck`) for declarative `rule-table@1` boundary/pricing/RBAC specs (`audit/rules/*.table.json`), enforcing `rows_sha256`, `owns`, `test_file`, `negative_controls`, `source_is_code_only`, and live-failing `known_violation` |
| `bin/contract-diff.py` | Blob-only hardened `git` structural contract comparator (`--repo`, `--base`, `--head`, `--fail-on-breaking`, `--json`, `--selfcheck`) classifying `BREAKING` vs `ADDITIVE` changes across OpenAPI/Swagger JSON, Python `BaseModel`/`@dataclass`/public callables/`argparse` flags, and TypeScript exported interfaces/types/functions |
| `bin/diff-mutants.py` | Diff-scoped negative-control micro-mutant verifier (`--repo`, `--base`, `--test-cmd`, `--max-mutants`, `--timeout`, `--json`, `--selfcheck`) running inside an isolated `0700` temp copy without mutating `--repo` |
| `bin/browser-guard.js` + `bin/live-verify-guard.py` | CSP-safe, zero-`eval` browser preload script and config renderer (`--render-init-script`, `--target-url`, `--allow-read-post`, `--fault`, `--localhost-only`, `--selfcheck`) blocking mutating requests and cross-host egress during Playwright/CDP verification |
| `bin/distill-lessons.py` | Read-only recurring confirmed-defect miner (`--repo`, `--min-occurrences`, `--propose`, `--out-dir`, `--json`, `--selfcheck`) over `audit/reviews/*.json` and `audit/decision/*.md`, staging candidate lessons outside `bin/lessons/` for human review |
| `bin/dispatch-report.py` | Parses start-of-line sub-supervisor terminal tags: `SM_DONE_MERGED:<sha>` (`0`), `SM_REFUSED:<reason>` (`1`), `SM_STUCK_NEED_HUMAN:<reason>` (`2`), no tag (`3`), `SM_READY_UNMERGED:<sha>` (`4`), `SM_DONE_REPORT:<id>` (`6`); `selfcheck` |
| `bin/spawn-sub-sup.sh` | Headless launcher for one fresh sub-agent-supervisor (`--mode solo\|batch`, `--max-checker-rounds` default 6, `--budget-usd` default 15.00, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`), relaying `dispatch-report.py` exit codes and catching batch self-merge violations; `--selfcheck` |
| `bin/progress-ledger.py` | `git-common-dir`-anchored `{task-id, phase, ts}` checkpoint ledger (`record`, `latest`, `status`, `stale --threshold-seconds N`, `ready [--batch-id ID]`, `selfcheck`) with immutable per-task `--batch-id` binding |
| `bin/pane-reaper.py` | Read-only `herdr` quiet-pane detector (`observe`, `quiet --threshold-seconds N`, `selfcheck`) tracking monotonic `revision`/`state_change_seq` counters across observations without killing or mutating panes |
| `bin/checker-progress.py` | Filters pi `--mode json` event streams: live tool progress to stderr, final assistant text from `agent_end` to stdout; `selfcheck` |
| `bin/loop-guard.sh` + `bin/run-round.sh` + `bin/prune-output.sh` | Round/spawn caps + identical-action restart/abort signals (`loop-guard.sh selfcheck`), wall-clock + idle watchdog with paired audit records (`run-round.sh selfcheck`), and deterministic log head/tail truncation (`prune-output.sh --selfcheck`) |
| `bin/new-worktree.sh` + `bin/sync-worktree-skills.sh` | Creates isolated maker git worktrees (`new-worktree.sh --selfcheck`) and materializes gitignored project-local skills across `.claude/skills/`, `.pi/skills/`, and `.agents/skills/` without escaping symlinks (`sync-worktree-skills.sh --selfcheck`) |
| `bin/reason.sh` | Read-only, tool-free reasoning one-shot resolved via `models.py resolve-slot --kind reason`, streaming `/dev/urandom` nonce-fenced `<untrusted_context_...>` via `O_NOFOLLOW` stdin temp files; `--selfcheck` |
| `bin/lesson-lookup.py` + `bin/lessons/` | Pure-stdlib BM25 ($k_1=1.5, b=0.75$, $3\times$ tag boost) failure-pattern retriever (`## Known failure patterns — DO NOT SKIP`), `git-common-dir`-anchored injection ledger, surgical `tag --lesson-id <id> --outcome helpful\|harmful` feedback, and `propose`/`mint` helpers over `bin/lessons/{debugging,testing,workflow}/`; `selfcheck` |
| `bin/lesson-curator.py` + `bin/lens-curator.py` | Read-only curation-signal reports for maker lessons (`retire-candidate \| watch \| keep`; `--selfcheck`) and checker lenses (`noisy-candidate \| watch \| keep` with multi-lens anti-contamination; `--selfcheck`) |
| `bin/teardown-check.sh` + `bin/close-out.sh` + `bin/close-out-evidence.py` | Post-integration cleanup verification (`teardown-check.sh --selfcheck`: `0` clean, `1` present, `3` UNKNOWN) and fail-closed mechanical worktree/branch/claim teardown (`close-out.sh --selfcheck`), routing `SM_TEAM_MODE=1` through `close-out-evidence.py` |
| `bin/ledger-lock.py` + `bin/team-events.py` + `bin/log-round.sh` + `bin/audit-log.py` | Bounded `flock` ledger writer & `verify-new-delta` object validator (`ledger-lock.py selfcheck`), opt-in `SM_TEAM_MODE=1` immutable `audit/events/<kind>/<id>.json` store (`team-events.py selfcheck`), per-round metrics logger (`log-round.sh --selfcheck`), and bounded `audit/INDEX.md` + per-task `audit/{flow,decision}/` manager (`audit-log.py selfcheck`) |
| `bin/caffeinate-guard.sh` + `bin/herdr-pane.sh` | Session-scoped macOS sleep guard with PID verification and TTL ceiling (`caffeinate-guard.sh --selfcheck`) and `herdr` maker/checker lifecycle helper (`herdr-pane.sh --selfcheck`) |
| `bin/doctor.sh` | Pre-flight diagnostics and interactive `--heal` installer: checks core tools, checker harness, companions (`herdr`, `ponytail`, `adhd`, `funes`, `trufflehog`), Bedrock `maxTokens` overrides, monorepo `.claude`/`.pi`/`.agents` skill discovery symmetry, optional `SM_OS_SANDBOX=1` kernel sandbox readiness, Funes `.funes.toml` TOFU + `auto-sync`, and Claude Code / Antigravity (`agy`) plugin staleness; `--selfcheck` |

---

## Scope-guard heuristic limitations & kernel sandbox

> **Scope guard for `pi` makers requires an explicit `--extension` flag at launch time** — there is no auto-discovery.
>
> Both `bin/scope-guard.py` and `bin/scope-guard-extension.ts` recognize literal patterns only — they are not a full shell parser, data-flow analyzer, or OS kernel sandbox, and will not be extended to chase endless shell obfuscations. In particular, they do not catch:
> - **(a)** redirections with no whitespace before the operator (e.g. `cat</etc/passwd`, `>/etc/foo`);
> - **(b)** indirect or deferred execution where the target arrives as runtime data (`find . -exec ...`, `xargs -0 sh -c ...`);
> - **(c)** interpreter library calls without visible literal paths (`os.system(...)`, Node `child_process`, Ruby/Perl backticks).
>
> Kernel-level filesystem write confinement around `<wt>` is provided by `bin/os-sandbox.sh` (macOS `sandbox-exec` / Linux `bwrap`), while the hook implementations remain fast, zero-overhead literal guardrails.

---

## Specialized review lenses

Per task, `secondmate` loads only the specialist disciplines the diff needs (`bin/lenses/<role>/ROUTER.md` + `bin/route-lenses.py` / `launch-checker.sh --auto-lenses`, or explicit `--lens <role>/<name>`):

| Role | Sub-lenses |
|---|---|
| **redteam** (security) | injection · access-control · server-side-requests · deserialization · secrets-supply-chain · llm · ci-workflows |
| **qa** (tests / behavior) | test-reality · coverage · risk-flagging · behavioral-contracts · integration-seams · concurrency-races · migration-compat |
| **architecture** (structure / boundaries) | coupling · boundaries |
| **reverse-engineer** (unfamiliar / third-party code) | dataflow · hidden-behavior · intent-vs-impl · unknown-code |
| **research** (groundedness) | groundedness · prior-art · assumption-audit |

Add a custom lens by dropping `bin/lenses/<role>/<name>.md` (starting with an `# H1` heading) and registering `[<name>](<name>.md)` in that role's `ROUTER.md`.

---

## GitHub Actions PR reviewer

`.github/workflows/reusable-review.yml` is a hardened, reusable, read-only PR-review workflow. Consumer repositories invoke it with a deterministic `test-command` and Jira secrets:

```yaml
name: Secondmate review
on:
  pull_request:
    types: [opened, synchronize, reopened]
  workflow_dispatch:

jobs:
  review:
    uses: eshwarvijay/secondmate/.github/workflows/reusable-review.yml@<40-hex-commit-sha>
    with:
      runner: self-hosted
      secondmate-ref: <40-hex-commit-sha>   # REQUIRED: full 40-hex (or 64-hex) commit SHA; branch names fail closed
      test-command: pytest -q
    secrets:
      JIRA_BASE_URL: ${{ secrets.JIRA_BASE_URL }}
      JIRA_EMAIL: ${{ secrets.JIRA_EMAIL }}
      JIRA_API_TOKEN: ${{ secrets.JIRA_API_TOKEN }}
```

Callers grant `contents: read`, `pull-requests: write`, and `checks: write`. The workflow installs hash-pinned [PiG](https://pi-in-go.dev/) (`bin/pins/`, never `curl | sh`), skips fork PRs rather than exposing secrets, maintains an append-only `v1`/`v2`/... review state comment thread, and requires `secondmate-ref` to be a full 40-hex (or 64-hex) commit SHA (empty values, `main`, or tag/branch names fail closed unless legacy `allow-unpinned-tools-ref: true` is explicitly set).

### Hardened tools, PR-test user, staged credentials and pinned downloads

- **Tools outside the PR workspace.** Step `Fetch pinned Secondmate tools` requires `secondmate-ref` to be a full 40-hex (or 64-hex) commit SHA before fetching into a fresh `mktemp -d "$RUNNER_TEMP/secondmate-tools-XXXXXX"`, verifying `HEAD == secondmate-ref`, empty `git status --porcelain --ignored`, `chmod -R go-w`, and exporting `SM_TOOLS_DIR`, `SM_TOOLS_SHA`, and `PYTHONDONTWRITEBYTECODE=1`. Nothing executable is read from `$GITHUB_WORKSPACE`, and PR checkouts set `persist-credentials: false`. `bin/verify-tools-integrity.sh` re-verifies the tools tree before review, before comment rendering, and inside `Post pass comment to Jira`. Passing `allow-unpinned-tools-ref: true` emits a `::warning::` that tools are mutable and disables SHA-pin guarantees.
- **PR tests as a separate OS user (`pr-test-user`).** When `pr-test-user` is set, `Run deterministic checks` delegates to `bin/run-pr-tests.sh`, executing `test-command` as an unprivileged OS user on a `tar` copy of the workspace after verifying metadata-server (`169.254.169.254:80`) and write-isolation boundaries. When empty, the workflow emits a `::warning::` and falls back to same-user execution.
- **Staged credentials (`staged-credentials-dir`).** When set (for example `/etc/secondmate-review/secrets`), Jira context and `run-supervised-review.sh` read regular, non-empty, non-symlink root-owned files (`jira-email`, `jira-api-token`, `bedrock-credentials`) instead of invoking `sm-gcloud`.
- **Pinned downloads & CI supply chain.** `bin/install-pig.sh` and `bin/install-ponytail.sh` verify SHA-256 / SHA-512 SRI pins from `bin/pins/` before extraction, and every workflow `uses:` action is pinned to a full commit SHA.
- **Inherent residual & owner mitigations.** Under a plain `pull_request` trigger, a repository writer with branch-push access controls the caller workflow file in their PR and could edit `runner`, `secondmate-ref`, `allow-unpinned-tools-ref`, `pr-test-user`, or `test-command`. Workspace/OS-user isolation defends against untrusted PR test code and prompt-injected checkers, **not** against a malicious workflow edit by a writer. Repository owners close that gap with: (1) an org/repo ruleset (`Require workflows to pass` before merging) running the review workflow from a protected ref (or a `pull_request_target`-style base-branch workflow that checks out PR head strictly as data), (2) branch push restrictions + `CODEOWNERS` on `.github/workflows/`, and (3) least-privilege dedicated runner credentials.
- **Repository CI (`tests.yml`).** `.github/workflows/tests.yml` runs on hosted `ubuntu-24.04` (`permissions: contents: read`, SHA-pinned actions, exact Python `3.12.10`, `python3 -m pip install --require-hashes --no-deps -r tests/requirements-ci.txt`) and executes `SM_DOCKER_TESTS=1 python3 -B -m pytest tests -q` (exercising `tests/test_workflow.py`, `tests/test_pr_hardening_scripts.py`, and the `ubuntu:22.04` container isolation suite `tests/test_pr_test_isolation_docker.py`).

### Bumping pinned downloads

To bump `pig`, `ponytail`, `funes`, or `trufflehog` in `bin/pins/` (via a reviewed PR to this repo, then updating callers' `secondmate-ref` SHA):
- **PiG:** fetch release asset digests via `gh release view vX.Y.Z -R Pi-in-Go/PiG --json assets` for `pig-X.Y.Z-{linux,darwin}-{amd64,arm64}.tar.gz` and write `<sha256>  <archive>` lines to `bin/pins/pig-X.Y.Z.sha256`.
- **Ponytail:** write `npm view opencode-ponytail@X.Y.Z dist.integrity` to `bin/pins/ponytail-X.Y.Z.integrity`.
- **Funes / TruffleHog:** write verified release SHA-256 digests to `bin/pins/funes-X.Y.Z.sha256` / `bin/pins/trufflehog-X.Y.Z.sha256`. Any version missing its pin file fails closed (exit 2).

### `gcloud` isolation on shared runners

On shared self-hosted runners where prior jobs might leave persistent `gcloud` credentials behind:
- **Isolate:** Step `Isolate gcloud configuration` creates a private `0700` `$RUNNER_TEMP/secondmate-gcloud-<run_id>-<attempt>-<random>` directory and exports `CLOUDSDK_CONFIG`.
- **Wrap:** Every `gcloud` call runs through `bin/sm-gcloud`, which enforces canonical `0700` ownership, checks `.sm-identity-verified`, and strips ambient `GOOGLE_APPLICATION_CREDENTIALS` / `CLOUDSDK_*` overrides.
- **Verify:** Step `Verify gcloud identity` (`bin/verify-gcloud-identity.sh`) logs the active account and, when input `expected-gcloud-account` is set (e.g. `github-review-runner@<your-gcp-project>.iam.gserviceaccount.com`), fails closed on any mismatch.
- **Clean up:** The final `if: always()` step revokes inside the isolated config, re-validates `device:inode` and canonical non-symlink ownership, and removes the temporary directory and Bedrock credential file (`tests/test_gcloud_isolation.py`).

### Incremental context, waivers and Jira pass comment

- **Prior review state (`bin/pr-review-state.py`):** Loads the latest trusted bot state for the PR (marking rebases/amends as `rewritten` and re-verifying shifted lines).
- **Untrusted context (`bin/pr-review-context.py`):** Includes capped PR/Jira descriptions and acceptance criteria (`jira-acceptance-criteria-field`), full bodies for new/edited comments since the state cursor, and ID-only listings for unchanged comments.
- **Maintainer waivers:** A non-author `OWNER`/`MEMBER` posts an unedited, unquoted line `secondmate:waive F-<12 hex> <reason>`. Waiving all blocking findings turns a strict `fail` into `pass` (errors are never waivable).
- **Jira pass comment (`bin/jira-pass-comment.py`):** Step `Post pass comment to Jira` runs just before `Enforce review result` (only when tests and `final_verdict` both pass, never on forks), reading optional inputs `jira-comment-email-secret`, `jira-comment-api-token-secret`, `jira-comment-excluded-authors`, or optional secrets `JIRA_COMMENT_EMAIL` and `JIRA_COMMENT_API_TOKEN`.
- **Base-tree attestations (`Select review mode`):** Step `Select review mode` reads `audit/reviews/*.json` strictly from the PR's base commit tree so a PR cannot self-attest its own branch commits.
- **Citation grounding:** Every context item carries `[ctx:<source>:<id>]`; findings without a resolvable `delivered_ids` citation or valid regular workspace `path:line` are flagged `⚠️ ungrounded` in the rendered comment (`ungrounded_finding_ids`).
- **Context caps** (single authoritative table — `tests/test_docs_defaults.py` fails if code and table drift):

| Setting | Default | Flag / env |
|---|---|---|
| PR / Jira description | 100000 chars | `--desc-cap` |
| Jira acceptance criteria | 50000 chars | `--ac-cap` |
| One comment | 30000 chars | `--comment-cap` |
| Full comments per source (PR, Jira) | 1000 | `--max-full` |
| Comment chars per source | 600000 | `--total-cap` |
| Listed-unchanged comments per source | 2000 | `--max-listed` |
| Supervisor context total (estimated tokens = bytes/3, hard bound) | 350000 tokens (1,050,000 bytes); range 3000..800000 | `--max-tokens` / `SM_CONTEXT_MAX_TOKENS` (flag wins) |
| Changed paths listed | 20000 | `--max-paths` |

---

## Model tiers

Triage (plus post-diff escalation via `bin/gate-kernel.py verify-diff`) selects a tier per dispatch with `--tier` (default `normal`):

- **`critical`** — frontier checker required (`R2`), paired with a maker from a different model family (`R1`).
- **`normal`** — open-weight or frontier maker paired with an open-weight or frontier checker from a different model family (`R1`).
- **`light`** — fast maker paired with a fast checker from a different model family (`R1`).

`bin/models.py` resolves both roles from `SM_MODELS_CONFIG` (`--model` flag > `SM_MAKER_MODEL` / `SM_CHECKER_MODEL` env > tier config), resolves planner/reason slots via `resolve-slot`, and validates fallback checkers via `check-fallback`.

**Fail-closed rules:**
- **`R1` (cross-family diversity):** Maker and checker must differ in model family (`unknown == unknown` also refuses). There is **no override**.
- **`R2` (`critical` frontier floor):** A `critical` dispatch refuses any non-frontier checker unless `--allow-light-checker --reason "<why>"` is explicitly supplied, which logs an audit entry to `SM_MODEL_OVERRIDE_LOG`.

See `bin/models.example.json` for the configuration schema — account inference-profile ARNs live exclusively in your local `~/.config/secondmate/models.json`, never in repository code.

---

## Configuration

All `SM_*` environment variables are optional and fall back to safe defaults (except `SM_MODELS_CONFIG`, which requires your account's profile ARNs once per machine):

| Var | Default | Purpose |
|---|---|---|
| `SM_MODELS_CONFIG` | `~/.config/secondmate/models.json` | Tier model config JSON (copy from `bin/models.example.json`); account profile ARNs live only here |
| `SM_CHECKER_MODEL` | unset (resolved from tier) | Checker model override (config key, profile ARN, or raw model ID); wins over tier config, loses to `--model` |
| `SM_MAKER_MODEL` | unset (resolved from tier) | Maker model override with the same precedence and `R1` enforcement as `SM_CHECKER_MODEL` |
| `SM_FALLBACK_CHECKER_MODEL` | `claude-sonnet-4-6` | In-session fallback checker model validated via `models.py check-fallback` when no external harness is installed |
| `SM_MODEL_OVERRIDE_LOG` | `${SM_LOOP_STATE:-.secondmate}/model-overrides.jsonl` | Append-only log of `--allow-light-checker --reason` and `--allow-model-override --reason` invocations |
| `SM_CHECKER_HARNESS` | `pi` | External checker CLI harness |
| `SM_CHECKER_PROVIDER` | `amazon-bedrock` | Provider passed to the checker harness |
| `SM_CHECKER_THINKING` | `high` | Checker reasoning effort |
| `SM_CHECKER_PROMPT` | `bin/checker-prompt.md` | Base adversarial checker prompt |
| `SM_REASON_HARNESS` | `pi` | CLI harness for `bin/reason.sh` |
| `SM_REASON_PROVIDER` | `amazon-bedrock` | Provider for `bin/reason.sh` |
| `SM_REASON_MODEL` | `r1` | Default reasoning slot/alias (`r1` / `gpt` / `sonnet` / raw ID) |
| `SM_COMMITTEE_PROVIDER` | `amazon-bedrock` | Provider for `bin/plan-committee.sh` |
| `SM_COMMITTEE_TIMEOUT` | `600` | Per-planner wall-clock timeout in seconds |
| `SM_COMMITTEE_REPOMAP` | `auto` (`0` off, `1` required) | Controls automatic `bin/repo-map.py` skeleton injection in `bin/plan-committee.sh` |
| `SM_COMMITTEE_REPOMAP_MAX_TOKENS` | `2500` | Token budget (`ceil(bytes/3)`) for `plan-committee.sh`'s injected codebase skeleton |
| `SM_AGENT_ROLE` | unset (`supervisor` \| `maker` \| `checker` \| `researcher`) | Role fence enforced across `gate-kernel.py`, `scope-guard.py`, `scope-guard-extension.ts`, `spawn-sub-sup.sh`, `plan-committee.sh`, `launch-checker.sh`, and `verify-gate.sh` |
| `SM_KERNEL_STATE_ROOT` | `<git-common-dir>/secondmate-state` | Outside-worktree root directory (`0700`) for `bin/gate-kernel.py` task state |
| `SM_OS_SANDBOX` | unset (`0`/empty = off, `1` = probe enabled) | Opts `bin/doctor.sh` into checking host kernel write-sandbox support (`bin/os-sandbox.sh --probe`) |
| `SM_FUNES_MEMORY` | unset (tri-state: auto-on in trusted `[repo_remotes]` repos, `1` = force on, `0` = hard off) | Controls shared Funes memory integration across `auto-sync-memory.py`, `sync-memory.sh`, `preserve-worktree-traces.py`, `mark-maker.sh`, `close-out.sh`, `close-out-evidence.py`, and `doctor.sh` |
| `SM_FUNES_AUTO_SYNC` | unset (`0` disables) | Kill-switch for detached background `auto-sync-memory.py` hooks/triggers while keeping manual `sync-memory.sh` available |
| `SM_FUNES_BIN` | unset (searches safe `PATH` + `~/.local/bin`) | Explicit absolute path override for the `funes` binary used by `auto-sync-memory.py` |
| `SM_FUNES_REMOTE` | unset | Remote URI (`gs://...` or `hf://...`) used by `doctor.sh --heal` when initializing `.funes.toml` non-interactively |
| `SM_AUTO_SYNC_QUIET_SECS` / `SM_AUTO_SYNC_MAX_BATCH_SECS` / `SM_AUTO_SYNC_PUSH_TIMEOUT_SECS` | `20` / `120` / `120` | Turn-coalescing quiet window, max batch window, and `funes push` timeout in seconds for `auto-sync-memory.py --worker` |
| `SM_HOLD_LEDGER` | `./decisions.jsonl` | Per-repo durable human-gate decision ledger for `bin/hold.py` |
| `SM_HOLD_DELTA_EQUIVALENCE` | unset (off) | Legacy mode only (ignored in team mode): `1` lets `hold.py check-merge` accept a later tip that adds only clean base merges and ledger commits, logging `hold_reused` |
| `SM_CLAIM_LEDGER` | `git-common-dir`-anchored `.secondmate/claims.jsonl` | Shared task-id claim ledger across all worktrees of a repo (`bin/claim-ledger.py`) |
| `SM_PROGRESS_LEDGER` | `git-common-dir`-anchored `.secondmate/progress.jsonl` | Shared checkpoint ledger across all worktrees of a repo (`bin/progress-ledger.py`) |
| `SM_PANE_LEDGER` | `git-common-dir`-anchored `.secondmate/panes.jsonl` | Shared `herdr` pane observation ledger (`bin/pane-reaper.py`) |
| `SM_LOOP_STATE` | `./.secondmate` | Loop-guard state directory (`merge-sequencer.sh` anchors its default lock to `<repo>/.secondmate/merge-sequencer.lock`) |
| `SM_ROUND_STATE` | unset (falls back to `SM_LOOP_STATE`, then `./.secondmate`) | Overrides where the maker writes/reads `round-state.md` and optional `feature-list.json` across restarts — expanded by `skills/secondmate/SKILL.md`'s maker-prompt closing boilerplate, not read by any `bin/` script |
| `SM_WT_ROOT` | `~/.secondmate-worktrees` | Parent directory where `bin/new-worktree.sh` creates isolated maker worktrees |
| `SM_MARKER_ROOT` | `~/.secondmate-markers` | Outside-worktree directory where `bin/mark-maker.sh` writes scope-guard markers |
| `SM_CAFFEINATE_ROOT` | `~/.secondmate-caffeinate` | Directory where `bin/caffeinate-guard.sh` stores its session-scoped PID guard |
| `SM_MAKER_ALLOW_CREDS` | unset | Set to `1` inside a maker session to allow credential-store commands (`security`, `gh auth`) otherwise denied by `scope-guard.py` |
| `SM_TEAM_MODE` | unset (legacy) | `1` enables multi-clone team mode (`audit/events/<kind>/<id>.json`, declared `--allow` scope, GitHub MERGE queue); `0`/empty = legacy; other values exit `2` |
| `SM_MERGE_QUEUE` | unset | `1` opts PR mode into GitHub MERGE queue enforcement (mandatory when `SM_TEAM_MODE=1`) |
| `SM_QUEUE_GRACE` | `60` | Seconds `merge-queue.py` tolerates a transient missing queue entry before reporting ejection |
| `SM_ALLOWED_PATHS` | unset | Newline-delimited allowed path globs for `verify-gate.sh` and `merge-sequencer.sh` (`--allow` flags override) |
| `SM_TEAM_VIEW` | `.secondmate/team-view` | Local git-ignored directory where `audit-log.py` renders `INDEX.md` under `SM_TEAM_MODE=1` |
| `SM_TEAM_EVENTS_DIR` | `<SM_AUDIT_DIR or audit>/events` | Event-store root override for `bin/team-events.py` |
| `SM_AUDIT_DIR` | `./audit` | Root directory for `bin/audit-log.py` (`audit/flow/`, `audit/decision/`, `audit/INDEX.md`) |
| `SM_METRICS_LEDGER` | `./audit/metrics.jsonl` | Legacy per-round metrics ledger (`bin/log-round.sh`); ignored in team mode |
| `SM_LENS_COVERAGE_LEDGER` | `git-common-dir`-anchored `audit/lens-coverage.jsonl` | Legacy lens-coverage ledger (`bin/verdict.py --lenses`); team mode writes `lens-coverage` events |
| `SM_LESSON_LEDGER` | `git-common-dir`-anchored `.secondmate/lesson-injections.jsonl` | Lesson injection ledger written by `bin/lesson-lookup.py --task-id` |
| `SM_LEDGER_LOCK_TIMEOUT` | `30` | Seconds `bin/ledger-lock.py` waits for a writer `flock` before failing closed |
| `SM_STRICT_CLEAN` | unset | `1` disables ledger-only-dirt tolerance in `bin/merge-sequencer.sh` |
| `SM_MERGE_LEDGER` | `<repo>/audit/merge-ledger.jsonl` | Legacy per-attempt merge ledger (`bin/merge-sequencer.sh`); team mode writes `audit/events/merge/` |
| `SM_MERGE_VIA_PR` | unset | `1` merges via GitHub PR (`--via-pr`); `0` forces legacy direct merge (`--direct`) |
| `SM_PR_TIMEOUT` | `1800` | Seconds PR mode polls `gh pr checks` before exiting `11` |
| `SM_PR_POLL_INTERVAL` | `20` | Seconds between PR check polls |
| `SM_MERGE_VIA_PR_AUDIT` | `0` | Legacy only (refused in team mode): `1` opens a follow-up `sm-pr/audit-<task>` PR for trailing ledger dirt |
| `SM_PR_MERGE_METHOD` | `merge` | PR merge method (`merge` preserves reviewed-SHA ancestry; `squash`/`rebase` are legacy-only and refused in queue mode) |
| `SM_CONTEXT_MAX_TOKENS` | `350000` (range 3000..800000) | Total cap, in estimated tokens (`ceil(bytes/3)`), of the CI supervisor context built by `bin/build-supervisor-context.py` (`--max-tokens` wins; see **Context caps** above) |
| `SM_TOOLS_DIR` / `SM_TOOLS_SHA` | set by workflow | Path and verified commit SHA of the isolated tools checkout outside `$GITHUB_WORKSPACE` in `reusable-review.yml` |
| `STAGED_CREDENTIALS_DIR` | empty | Optional root-owned directory containing `bedrock-credentials`, `jira-email`, and `jira-api-token` for isolated CI runners |
| `SM_PR_TEST_HOME_BASE` / `SM_PR_TEST_PROBE` | `/home` / `169.254.169.254:80` | Internal test overrides for `bin/run-pr-tests.sh` user home parent and blocked metadata-server probe |

---

## Companions & manual install / selfcheck verification

### Companions (managed by `/secondmate-doctor`)

| Companion | What it adds | Install |
|---|---|---|
| **pi** | Default multi-model checker, planner, and reasoning CLI | `npm install -g @earendil-works/pi-coding-agent` |
| **herdr** | Native multi-pane worktree, maker agent, and checker pane orchestration | `brew install herdr` |
| **ponytail** | Simplicity & over-engineering discipline (`full` rounds 1–2, `ultra` round 3+) | `claude plugin install ponytail@ponytail` |
| **adhd** | Divergent cognitive-frame exploration for `critical` / open-ended architecture | `claude plugin marketplace add UditAkhourii/adhd && claude plugin install adhd@adhd` |
| **funes** + **trufflehog** | SHA-256-pinned team session memory (`gs://` / `hf://`) + fail-closed secret scanner | Installed automatically via `bin/doctor.sh --heal` when `SM_FUNES_MEMORY=1` |

### Manual install & full selfcheck suite

```sh
# Install from a local clone
claude plugin marketplace add /path/to/secondmate
claude plugin install secondmate@secondmate
agy plugin install /path/to/secondmate

# Run every built-in script selfcheck
bin/verdict.py selfcheck && bin/loop-guard.sh selfcheck && bin/verify-gate.sh --selfcheck \
  && bin/prune-output.sh --selfcheck && bin/run-round.sh selfcheck && bin/reason.sh --selfcheck \
  && bin/plan-committee.sh --selfcheck && bin/doctor.sh --selfcheck && bin/scope-guard.py selfcheck \
  && bin/mark-maker.sh --selfcheck && bin/new-worktree.sh --selfcheck && bin/sync-worktree-skills.sh --selfcheck \
  && bin/herdr-pane.sh --selfcheck \
  && bin/log-round.sh --selfcheck && bin/caffeinate-guard.sh --selfcheck && bin/checker-progress.py selfcheck \
  && bin/hold.py selfcheck && bin/committee-output.py --selfcheck \
  && bin/claim-ledger.py selfcheck && bin/progress-ledger.py selfcheck && bin/pane-reaper.py selfcheck \
  && bin/merge-sequencer.sh --selfcheck \
  && bin/dispatch-report.py selfcheck && bin/launch-checker.sh --selfcheck && bin/models.py --selfcheck \
  && bin/spawn-sub-sup.sh --selfcheck \
  && bin/lesson-lookup.py selfcheck && bin/teardown-check.sh --selfcheck && bin/close-out.sh --selfcheck \
  && bin/audit-log.py selfcheck && bin/ledger-lock.py selfcheck && bin/team-events.py selfcheck \
  && bin/scope-drift.py selfcheck \
  && bin/session-activate.sh --selfcheck && bin/session-holds.sh --selfcheck \
  && bin/session-staleness.sh --selfcheck \
  && bin/hold-watch.sh --selfcheck \
  && bin/pr-review-context.py selfcheck && bin/jira-pass-comment.py selfcheck && bin/build-supervisor-context.py selfcheck \
  && bin/review-attestation.py selfcheck \
  && bin/verify-tools-integrity.sh --selfcheck && bin/run-pr-tests.sh --selfcheck \
  && bin/install-pig.sh --selfcheck && bin/install-ponytail.sh --selfcheck \
  && bin/install-funes.sh --selfcheck && bin/install-trufflehog.sh --selfcheck \
  && bin/init-repo-funes.sh --selfcheck && bin/preserve-worktree-traces.py --selfcheck \
  && bin/auto-sync-memory.py --selfcheck \
  && bin/audit-to-funes.py selfcheck && bin/handover.py --selfcheck \
  && bin/lesson-curator.py --selfcheck && bin/lens-curator.py --selfcheck \
  && bin/repo-signals.py --selfcheck && bin/rule-table-sync.py --selfcheck \
  && bin/gate-kernel.py --selfcheck && bin/worker-loop-guard.py --selfcheck \
  && bin/loop-controller.py --selfcheck && bin/eval-bench.py --selfcheck \
  && bin/route-lenses.py --selfcheck && bin/repo-map.py --selfcheck \
  && bin/contract-diff.py --selfcheck && bin/diff-mutants.py --selfcheck \
  && bin/live-verify-guard.py --selfcheck && bin/distill-lessons.py --selfcheck \
  && bin/os-sandbox.sh --selfcheck \
  && echo ALL_OK

# Run offline behavioral eval corpus + pytest suite
python3 -B bin/eval-bench.py --offline
uv run --with pytest --with pyyaml python -m pytest tests -q
claude plugin validate .
```
