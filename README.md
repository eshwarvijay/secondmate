<p align="center">
  <img src="assets/secondmate.svg" alt="secondmate" width="240" />
</p>

<h1 align="center">secondmate</h1>

<p align="center">
  <em>Your agent writes the code. A different model tries to break it.<br/>Only what survives ships, and only when you say go.</em> 🐾
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Claude_Code-plugin-6E56CF?style=flat-square" alt="Claude Code plugin" />
  <img src="https://img.shields.io/badge/version-0.1.61-4C8BF5?style=flat-square" alt="version 0.1.61" />
  <img src="https://img.shields.io/badge/bash_+_python-informational?style=flat-square" alt="bash + python" />
  <img src="https://img.shields.io/badge/license-MIT-3FB950?style=flat-square" alt="MIT" />
  <img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/eshwarvijay/secondmate/main/.github/badge-clones.json&style=flat-square" alt="clones" />
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/eshwarvijay/secondmate/main/.github/clones-chart.svg?v=26" alt="plugin downloads over time" width="600">
</p>

---

**secondmate** is a Claude Code plugin that makes your AI coding agent check its own work with a second opinion.

When an agent writes code, the *same* agent usually reviews it, so it misses its own mistakes. secondmate
splits the job in two: one agent **writes** the change (the **maker**), a **different AI model reviews** it
(the **checker**), and nothing gets merged until the checker passes it, the change clears an automated safety
gate, and you give the final OK.

Because the checker is a *different model* than the maker, it catches bugs the maker is blind to. secondmate
also keeps long runs from going off the rails, remembers your decisions across restarts, and can hand hard
analysis to a reasoning model on the side. Works with any coding-agent CLI.

## ⚡ Quick start

```sh
claude plugin marketplace add eshwarvijay/secondmate
claude plugin install secondmate@secondmate
# restart Claude Code, then let it set itself up — you just approve each step:
/secondmate-doctor
```

Teammates: see [docs/TEAM-SETUP.md](docs/TEAM-SETUP.md) for the one-time models config (your account's inference-profile ARNs) and what changes for you.

Then run any change through the loop:

```sh
/loop-task add a rate limiter to the API and prove it works
```

secondmate spawns the maker in an isolated worktree, runs a **different model** as an edit-locked checker,
gates on its `{verdict}` plus a clean `verify-gate`, and asks you before anything merges. Need a quick
read-only analysis? `/secondmate-reason why does this test flake only in CI?`

## 🔁 How it works

Once your task is iterative, verifiable, and risky/outward-facing, the top-level supervisor never runs
this loop itself — it dispatches a **fresh sub-agent-supervisor** (solo for one task, or one of up to 10
running concurrently in a batch) that executes every stage below inside its own context, then reports
back. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the dispatch mechanics.

```mermaid
flowchart LR
    A[loop-task: goal] --> P[plan-committee<br/>6 models in parallel]
    P --> S[supervisor: Sonnet<br/>synthesizes plan]
    S --> M[maker<br/>Claude or pi+GLM-5.3 --thinking max]
    M --> C[checker<br/>tier model, read-only]
    C --> V{verdict}
    V -- fail --> S2[supervisor<br/>synthesizes fix plan]
    S2 --> M
    V -- pass --> G{verify-gate}
    G -- refuse --> M
    G -- pass --> H{{your approval}}
    H -- merge --> D[ship]
```

> The planning committee runs unconditionally for every task, inside the dispatched sub-agent-supervisor's
> own context. For complex tasks it runs 6 open-weight models (DeepSeek-R1, Qwen3-Next-80B, Qwen3-Coder-Next, Kimi K3 (bedrock cross-region inference profile: global.moonshotai.kimi-k3), Mistral-Large-3, GLM-5) in parallel, each covering a different dimension. The sub-supervisor (Sonnet) synthesizes all outputs into one consolidated plan, then routes to the right maker: **Claude** for tasks needing judgment or MCP tools, **pi + the GLM 5.3 profile of the tier config (`--thinking max`)** for well-specified pure-code tasks.
>
> On a checker `fail`, the sub-supervisor synthesizes a fix plan and hands it back to the **same maker** (task-scoped agent name, same worktree) — never fixes inline. The supervisor never writes project code.

> Deeper dive: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — roles, the guarantee behind every stage, and the full component map.

> 💡 **Best with [herdr](https://herdr.dev/).** Inside herdr the full loop runs natively: `herdr worktree create` spawns the maker worktree + workspace in one call; the pi maker runs as a lifecycle-tracked `herdr agent` (blocked recovery, stall detection); the checker runs via `herdr pane run` + `pane wait-output` — no timeout caps, no silent failures. Anywhere else secondmate falls back to headless sub-agents with the same guards.

## 🧰 What's inside

| Component | What it does |
|---|---|
| `secondmate` skill | The full SOP: plan-committee → triage → spawn → check → gate → hold → integrate |
| `secondmate-handover` skill | Governed cross-teammate session & task handover SOP across `claude`, `pi`, and `agy` (`list` → `prepare-and-verify` → mandatory `hold.py` human verification gate → `activate` → resume exact Secondmate stage → `complete` / `release`) |
| `drift-report` skill | Read-only, on-demand check of this repo's own README/ARCHITECTURE/SKILL.md docs against its own `bin/` scripts (flags, defaults, selfcheck forms) — catches a doc claim that no longer matches reality before `git push`; reports only, never wired into the SOP loop |
| `bin/plan-committee.sh` | `--mode full` (6 parallel pi planners) or `--mode plan-of-3` (3 orthogonal read-only lenses shuffled into blind `Candidate 1..3` labels + blind Judge synthesis with `hybrid_grafts`), resolved via `models.py resolve-slot`; injects a bounded, nonce-fenced codebase skeleton from `bin/repo-map.py` (`--repo-map` / `--no-repo-map`) so `--no-tools` planners see real repository structure; fast-fails `<2s` on fatal provider cutoffs (`committee-output.py` exit `3`) without retry storms; JSON-validates output, retries malformed responses once, and refuses to overwrite another task's planning directory |
| `bin/repo-map.py` | Pure-stdlib AST/signature codebase skeleton map (`--repo`, `--focus`, `--max-tokens 4000`, `--cache`, `--json`, `--selfcheck`): strips function bodies across Python, TypeScript/JS, Go, Rust, Bash, and Terraform, ranks files by cross-file symbol references + `--focus` neighborhood boost within a strict `ceil(bytes/3)` budget, and caches by git HEAD tree SHA under `<git-common-dir>/secondmate-repomap/` |
| `bin/committee-output.py` | Extracts final planner prose from pi's JSON event stream, classifies fatal provider errors (exit `3`) vs transient throttles (exit `4`) vs malformed tool-call output (exit `1`), and supports blind `plan-of-3` candidate shuffling + `hybrid_grafts` validation |
| `bin/gate-kernel.py` | Outside-worktree (`<git-common-dir>/secondmate-state/<task-id>/`, `0700`/`0600`, `O_NOFOLLOW`) post-condition diff risk escalator (`verify-diff` inspecting `120000` symlinks, `- -` binaries, Andon-style net hunk sink growth, `intent-drift`, and Python AST `slop`), `verify-inherited` takeover reconciler, `SM_AGENT_ROLE` child-session fence (`check-role`), and post-LGTM `freeze`/`reopen`/`check-freeze` guard; `--selfcheck` |
| `bin/worker-loop-guard.py` | 5-layer deterministic worker tool-call loop detector (`burst_cap`, `canonical_repeat`, `per_op_budget`, label-stripped `0.1`-rounded `A-B-A-B` stale-call hash detector with `novel_results` epoch, and number-masked `tool_error_streak` injecting `[Repeated failure]` guidance at strike 3); `--selfcheck` |
| `bin/loop-controller.py` | Multi-round trajectory arbitrator & negative-memory ledger (`ESTABLISHED` tool-proven facts, `KNOWN FALSE` refuted hypotheses, `Already tried`): detects Round-2+ `tree_sha` and stdin `git patch-id --stable` `A->B->A` oscillation, Verify-No-Diff, and Fix-Scope Churn; enforces strict 1-to-1 lineage (root-file `Makefile:10` safe) for 1-shot de-anchored `+1`-tier `PERMIT_ROUND_4_CLEANUP`; routes `diagnose-escape` to Path E3a Non-Relaxing Andon Hold or `prepare-pivot` Path E3b forward clean-slate commit (`git read-tree --empty && git read-tree <base-sha>`); `--selfcheck` |
| `bin/eval-bench.py` | 3-tier behavioral eval & benchmark harness (`tests/eval_corpus/`): `--offline` (`<5s`, `$0` deterministic replay across 20 cases), `--live` (8 seeded defects + 4 benign controls enforcing `R1`, reporting `PROVIDER_UNAVAILABLE` exit `3` honestly when cut off), and `scorecard` (`$0` passive `asset_pin_sha256` + historical precision/escape telemetry); `--selfcheck` |
| SessionStart hook | Surfaces durable open decisions each session so a restart never drops a pending gate |
| `bin/session-staleness.sh` (SessionStart hook) | Surfaces `bin/doctor.sh`'s own secondmate plugin staleness detection (via `doctor.sh --staleness-json`, the same SHA/version comparison `/secondmate-doctor` uses — never a second copy of that logic) at the start of every session; advisory only, silent when the status is `ok`, always exits 0 |
| `bin/scope-guard.py` (PreToolUse hook) | Confines a **marked maker session** to its own worktree — denies Bash/Read/Edit/Write/NotebookEdit outside it, credential-store commands (Keychain, `gh auth`, incl. wrapped in `sh -c`/`eval`), and common Bash evasions (shell-var indirection, inline `python3 -c`/`node -e`, any pipeline ending in a shell interpreter); recognizes literal patterns only — see the limitation callout below for what it permanently does not catch; no-op for the supervisor's primary checkout |
| `bin/scope-guard-extension.ts` | **pi extension equivalent** of scope-guard.py — denies the same tool calls and patterns for pi maker sessions; uses pi's `tool_call` event instead of Claude's PreToolUse hook; activated by same `mark-maker.sh` convention; same heuristic limitations Apply |
| `bin/mark-maker.sh` | The one shared call every maker-launch site uses to drop the scope-guard marker **outside** the worktree, keyed by the worktree's realpath; refuses to mark anything but an isolated linked worktree (never the primary checkout) |
| `bin/os-sandbox.sh` | Defense-in-depth OS-kernel filesystem write-confinement wrapper (`--worktree <wt> [--allow-path <dir>...] [--allow-git-commit] [--deny-net] [--require-sandbox \| --best-effort] -- <cmd>`, `--probe`, `--selfcheck`) using macOS `sandbox-exec` (`-D` parameterized SBPL) or Linux `bwrap` to block writes outside `<wt>` and `/tmp` while write-protecting `<git-common-dir>/{hooks,config,info}`, `<wt>/.git`, and `~/.secondmate-markers` |
| `bin/hold.py` | Durable human-gate decisions (`hold` / `answer` / `open` / `next`); `hold`/`answer` support an optional `--sha` that binds a decision to the exact commit it applies to, and `next` hands back exactly one oldest-open decision at a time; a successful `answer` prints an advisory reminder that the decision should represent a genuine human call, not a self-answered hold. Every `answer` REQUIRES `--token TOK`, a deterministic hash of the hold record's own immutable fields (id, ts, task, q, sha/batch entries) printed by `hold`/`open`/`next` next to the hold — proves the answer is bound to the exact record actually surfaced, not just a leaked/guessed bare id; a missing or mismatched token is rejected with a distinct error that never echoes the expected value. `hold --entries-file PATH` opens a CONSOLIDATED BATCH hold instead (capped at 10 entries, the same hard N=10 fan-out cap) — one JSON list of `{task_id, checked_sha, checker_verdict_path}`; every entry's `checker_verdict_path` MUST resolve to a genuinely valid verdict envelope per `bin/verdict.py`'s OWN authoritative contract (reused directly, never a second, looser parallel definition — its closed verdict-word enum plus its findings-shape/location validation for a "fail" verdict) or the WHOLE call is rejected (no ledger write) — never a placeholder digest for a missing/bogus verdict artifact; each entry's digest is machine-derived from that real envelope (verdict, findings count, distinct files those findings flagged, and `lens_coverage`'s own lens names) rather than a typed-fresh summary; `answer ID --token TOK --approve "id,id" --reject "id,id"` closes it structurally (one token for the whole batch), every entry classified exactly once (a duplicate task-id within one list, or split across both, is rejected outright, never silently deduped); `check-merge --id ID --sha SHA --task T` is the READ-ONLY merge authorization used by `merge-sequencer.sh --via-pr`: exit 0 only if hold `ID` exists, is ANSWERED, and is bound to exactly `SHA` (single hold: its `--sha`; batch hold: `T`'s entry `checked_sha` AND `T` in the answer's approved list), otherwise exit 1 with the reason on stderr (writes nothing). Legacy mode only: `check-merge` also accepts a LATER tip when env `SM_HOLD_DELTA_EQUIVALENCE=1` is set and the tip only adds clean merges of the base branch and audit/ledger commits on top of the approved sha, leaving the task's own files byte-identical (any uncertainty refuses); each such acceptance appends one `hold_reused` line to the decision ledger (default OFF) |
| `bin/hold-watch.sh` | Detection-only watchdog over `hold.py open`, for a dispatcher that cannot see the parked herdr pane: polls every `--interval` seconds (default 30) until `--timeout` seconds (default 1800) elapse. On the first match prints that hold's FULL block exactly as `open` renders it (anchor `[id] (task) question`, continuation lines of a multi-line question, and indented batch sub-entries), exit 0; on timeout prints one cron-friendly `NO-HOLD:` line, exit 3. `--task` is exact-equality only against hold.py's own task-id charset (an explicitly supplied empty `--task=` is a loud exit 2, never "match any") and is never routed through eval/sh. WARNING corruption lines are forwarded to its own stderr and never match. Each poll is bounded by the REMAINING budget (a hung `hold.py open` cannot overrun the deadline), zero-padded `--interval`/`--timeout` are base-10 (capped at one year), and nothing the script spawns outlives it (a dispatcher piping its stdout sees EOF at exit). Backgrounded SIGINT (POSIX force-ignored for non-job-control `&` children, untrappable from bash) is self-healed: the script detects the silently no-op INT trap via `trap -p INT`, resolves the real interpreter through a bounded, group-tracked child (a mid-resolution TERM reaps the wrapper's whole tree, orphaning nothing), and execs it to reset the disposition — `kill -INT $!` → 130, `kill -TERM $!` → 143. Purely read-and-report: never answers a hold, writes to the ledger, or acquires a lock; `--selfcheck` exercises its real round-trips only inside its own throwaway scratch ledger — an inherited `SM_HOLD_LEDGER` is refused outright (exit 4) and the round-trip ledger path is asserted inside that scratch dir, so the read-only invariant is enforced, not just documented |
| `bin/claim-ledger.py` | Atomic task-id claims for concurrently-running sub-agent-supervisors, each in its own worktree — `claim`/`release --token`/`steal --reason`/`heartbeat`/`reap --stale-after`/`status`, append-only JSONL guarded by the same `fcntl`-based ledger lock as `hold.py`; defaults to the shared `git rev-parse --git-common-dir` location so every worktree of a repo agrees on one ledger (not a CWD-relative path); `release` requires a real `secrets.token_hex` proof minted by `claim`/`steal`, not just a repeatable `--owner` label; `steal` is a mandatory-reason human override that re-folds the ledger fresh inside the lock (no TOCTOU); `claim`/`steal` optionally take `--scope KIND:KEY=OPERATION` and/or `--intents "target:op,..."` (emitting stderr-only advisory overlap warnings at claim time without blocking `token=` output, never carried forward across `steal`); read-only `conflicts` (`--scope` and/or `--intents`) exits 1 on semantic/path collisions; sidecar `heartbeat` + read-only `reap --stale-after <dur> [--json]` surface stale open claims for human review (exits 1 if stale, 0 if clean, 3 UNKNOWN on corrupt ledger; never auto-releases) |
| `bin/verify-gate.sh` | Pre-integration gate: clean tree/index, no unfinished Git operation, nonempty diff, exact `--checked-sha`, optional `--verdict-file` (proving a `pass` checker envelope before `--test`), optional `--freeze-task` (engaging post-LGTM review-freeze), credential-scrubbed `--test` subshell (`GH_TOKEN`, `GITHUB_TOKEN`, `AWS_*`, `*_API_KEY`, `*_TOKEN`, `*_SECRET`, `SSH_AUTH_SOCK`, `GIT_ASKPASS` stripped), `SM_AGENT_ROLE` child-session guard, and repeatable `--allow PATTERN` (or newline `SM_ALLOWED_PATHS`). Team mode requires scope. Scope measures authored changes from the merge base, not unrelated new upstream files; query errors refuse |
| `bin/scope-drift.py` | Read-only declared-scope report: `--worktree PATH --base REF --allow PATTERN` (repeatable; optional `--json`); standalone comparison is endpoint-based, unlike the gate’s merge-base comparison. Enumerates nested untracked files, validates glob classes, and refuses Git query errors; `selfcheck` |
| `bin/scope-overlap.py` | Read-only cross-clone advisory: `--repo OWNER/REPO --scope KIND:KEY=OP` (repeatable; `--exclude-pr N`, `--limit N`, `--json`). Compares exact-name open-PR scope declarations, surfaces undeclared/invalid scopes, never terminates work. Failed/truncated queries are UNKNOWN (3), not no conflicts. Invalid team mode refuses before querying GitHub, including direct `fetch_prs()` calls |
| `bin/merge-sequencer.sh` | Validates a linked worktree, takes a bounded clone-local lock, reruns the exact-SHA gate, validates the branch and (PR mode) answered SHA-bound human hold. Legacy direct mode retains bounded push-race recovery; legacy PR mode retains CI polling and optional `--audit-followup`. `SM_TEAM_MODE=1` requires `--via-pr`, declared `--allow` scope, a GitHub MERGE queue and independent candidate CI; no legacy fallback, append-ledger conflict resolution, or automatic audit followup. Polls through `merge-queue.py`; pending/timeout or failed PR creation retains remote work/resources for inspection. Already-merged resumption proves the same reviewed-work structure/tree against the observed merge's pre-integration base. Observed merge must pass fresh-fetch/ancestry checks before cleanup; conditional expected-head remote deletion never force-updates a branch. Team records are immutable merge events; SUCCESS event-write failure exits 9 rather than reporting completion. `--preflight-only` uses fetched `merge-tree` (6 conflict / 7 unsupported or failed / 8 clean). See `docs/team-workflow.md` and ARCHITECTURE “PR mode” for contracts, legacy paths and setup |
| `bin/merge-queue.py` | `discover --repo DIR --base BRANCH` checks remote MERGE-queue policy; `merge --repo DIR --base BRANCH --pr N --head SHA [--timeout S] [--interval S] [--grace S]` enqueues with exact head and observes merge. Bounded API calls, strict schemas and policy revalidation; exits 0 only for observed MERGED, 9 unknown, 10 ejected/failed/closed, 11 timeout, 12 refused, 2 usage. Does not provision settings, bypass protection, or cancel timed-out remote work |
| `bin/models.py` | Tier-aware model resolver for every dispatch: `resolve` picks the maker/checker per role and tier from `SM_MODELS_CONFIG` (`--model` flag > `SM_*_MODEL` env > tier config), `ponytail-level` maps the loop round to a ponytail level, R1 (maker/checker family diversity, no override) and R2 (critical tier needs a frontier checker; `--allow-light-checker --reason` is the only escape, logged to `SM_MODEL_OVERRIDE_LOG`) refusals, and `show` prints the one-line disclosure tag for holds; `--selfcheck` |
| `bin/models.example.json` | Placeholder tier model config — copy to `~/.config/secondmate/models.json` and fill in your account's profile ARNs (they live only in this user config, never in code) |
| `bin/launch-checker.sh` | Edit-locked (`--exclude-tools edit,write`) cross-model checker + verdict-envelope contract; optional `--auto-lenses` (`[--auto-tier] [--write-lenses FILE]`) invokes `bin/route-lenses.py` against `--diff-base` to merge and deduplicate specialist lenses automatically; optional `--raw-spec FILE` / `--raw-spec-text TEXT` injects the verbatim original ticket/AC inside nonce-delimited untrusted framing (`AC-1..AC-N` requirement verification) before the supervisor's standing addendum so the checker cross-checks both code and supervisor spec against the source requirement; takes `--tier {critical,normal,light}` (default `normal`) and resolves its checker model through `bin/models.py` (no hard-coded default); streams pi's `--mode json` output through `checker-progress.py` for live progress visibility; exports `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` so any claude-based checker session (harness or fallback) runs with Claude Code per-project auto-memory off — deterministic context every round, never per-cwd accumulated `MEMORY.md` state (pi-based checkers unaffected). `--model`/`--provider` passed after `--` are refused (they would silently override the tier-resolved checker, the last flag wins) unless `--allow-model-override --reason TEXT` is given, which is logged to `SM_MODEL_OVERRIDE_LOG` as a `passthrough-model-override` line |
| `bin/route-lenses.py` | Deterministic specialist lens & tier router (`--repo`, `--base`, `--paths`, `--csv`, `--json`, `--selfcheck`) mapping changed paths, diff hunks, and `repo-signals.py` hotspots to deduplicated `bin/lenses/*/*.md` IDs (with non-evictable `redteam/*` priority) and recommended `light \| normal \| critical` tiers |
| `bin/verdict.py` | Parse the checker's `{verdict}` → exit `0` pass / `1` fail / `2` error·refused·ambiguous; with `--lenses <list>` cross-checks lens coverage; with `--owner-decisions` prints optional spec-silent human escalation items as JSON; enforces findings validation for `fail` verdicts (must have file:line or `[NOLOC]`) |
| `bin/review-attestation.py` | Creates and validates a small, git-versioned `audit/reviews/<jira-key>--<task>.json` record from each round's final checker envelope: exact base/checked SHAs, checker identity, per-round verdicts/findings/diagnostics/lens coverage, tests and references to the narrative audit. It deliberately excludes raw model transcripts; a final non-pass cannot create an attestation. `create` requires non-empty, all-`true`, known `lens_coverage` (from `bin/lenses/`) on the final round by default (`--allow-empty-lenses` opts out for legacy/no-lens runs); `validate` stays backward-compatible for older attestations with empty `lens_coverage` by default and adds `--strict-lenses` to enforce non-empty known lenses. The record is written atomically (temp + `os.replace`) under the same `audit/INDEX.md.lock` writer lock as `audit-log.py`. |
| `bin/pr-review-state.py` | Selects the LATEST trusted bot review state for the same repo+PR (ancestry of its head SHA is information only: `prior_relation` = `ancestor`/`rewritten`/`unknown`, because amended/rebased PRs never keep ancestors) and renders the next compact versioned comment with maintainer waivers (preserving non-security waivers across line shifts via scoped `SF-...` structural fingerprints alongside primary `F-...` IDs), optional `owner_decisions`, an effective gate verdict and the context cursor. Subcommands `select`, `render`, `prior-md`, `history`, `next-link` (Link-header pagination). `render --checker-verdict` (the strict `verdict.py` result) is required and fail-closed: a waiver can only turn a strict `fail` into `pass`, never an `error`/ambiguous result. Every persisted state field is type-validated; a malformed trusted comment is skipped, never a crash. Untrusted text is neutralised (`<!--` → `&lt;!--`), the state JSON escapes `<`/`>`, and the LAST marker in a body wins, so finding text can never forge state. Only unresolved findings are carried into the next checker prompt. |
| `bin/pr-review-context.py` | Builds the UNTRUSTED review context (Jira + PR description/comments) with caps, an incremental read cursor (new/edited in full, unchanged listed by id) and verified maintainer waivers. Trust: GitHub OWNER/MEMBER/COLLABORATOR humans only; Jira `atlassian` accounts minus excluded authors and our own notes. Prints counts/ids only; `selfcheck` |
| `bin/jira-pass-comment.py` | Renders (`render`, exit 3 unless the final state is a pass) and idempotently posts (`post`, urllib only, one comment per PR via a comment property) a short Jira "automated review passed" comment built from review history; never transitions an issue, HTTP errors print status only; `selfcheck` |
| `bin/sm-gcloud` | The only way the review workflow/scripts call `gcloud`: fails closed unless `CLOUDSDK_CONFIG` is the per-run isolated dir and the identity marker exists, and runs gcloud with ambient credential/identity env vars removed (`env -u`) |
| `bin/verify-gcloud-identity.sh` | Logs the gcloud account for the run and fails unless it equals `EXPECTED_GCLOUD_ACCOUNT` (when set); writes the marker `sm-gcloud` requires |
| `bin/verify-tools-integrity.sh` | Fails closed (exit 1) unless `$SM_TOOLS_DIR` is a plain git checkout at exactly `$SM_TOOLS_SHA` with an empty `git status --porcelain --ignored` (an edited script, a planted `json.py` or a `__pycache__` all show up); ignores a booby-trapped `.git/config` (`core.fsmonitor`/hooks). The workflow runs it before the reviewer, before the render step and in the Jira pass-comment step; `--selfcheck` |
| `bin/run-pr-tests.sh` | `--user U --workspace W --log FILE -- '<cmd>'`: runs the PR's own test command as a separate unprivileged OS user (`sudo -n -u U`). Exit 2 and nothing run unless `sudo -n -u U` works AND an isolation self-test passes as U (TCP connect to `169.254.169.254:80` fails; `$SM_TOOLS_DIR`, `$RUNNER_TEMP` and W are not writable). Then: wipe `/home/U/work`, copy W with `tar` (symlinks archived, never followed), run `env -i HOME=/home/U PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 CI=true TERM=dumb bash -o pipefail -c 'cd /home/U/work && <cmd>'` with output teed to FILE, then always kill every remaining process of U and remove the work dir. Exit status = the command's; `--selfcheck` |
| `bin/install-pig.sh` | `--version V --pins-dir bin/pins --install-dir D [--archive PATH]`: installs PiG only if the archive's sha256 equals the line for this platform in `bin/pins/pig-<V>.sha256` (verified BEFORE extracting; only the regular file `pig-<V>-<platform>/pig` is extracted, links rejected; missing pin/platform line/mismatch = exit 2, nothing installed); download from the pinned GitHub release URL with `curl --proto =https --tlsv1.2`; `--selfcheck` |
| `bin/install-ponytail.sh` | `--version V --pins-dir bin/pins --dest D [--tarball PATH]`: same for the `opencode-ponytail` npm tarball against the SRI in `bin/pins/ponytail-<V>.integrity`; extracted with `tar` (no npm, no lifecycle scripts) to `D/node_modules/opencode-ponytail`; links/traversal rejected; `--selfcheck` |
| `bin/install-funes.sh` | `--version V --pins-dir bin/pins --install-dir D [--binary PATH]`: installs a SHA-256-pinned `eshwarvijay/funes` (GCS-enabled fork) prebuilt binary (`arm64-apple-darwin`, `x86_64-linux`, `aarch64-linux`; Intel macOS fails closed with build-from-source guidance); copies `--binary` into `0700` workdir before hashing (no TOCTOU), verifies sha256 strictly BEFORE `chmod +x` or `--version` / `config --help`; `--selfcheck` |
| `bin/install-trufflehog.sh` | `--version V --pins-dir bin/pins --install-dir D [--archive PATH]`: installs a SHA-256-pinned `trufflesecurity/trufflehog` release binary (`{darwin,linux}_{amd64,arm64}`) verified against `bin/pins/trufflehog-<V>.sha256` before extraction/execution; `--selfcheck` |
| `bin/init-repo-funes.sh` | Declarative per-repository `.funes.toml` (`[memory] remote = "gs://..." \| "hf://..."`) validator, writer, and TOFU trust helper (`--remote`, `--trust-existing --expected-remote`, `--check`, `--validate-remote`); rejects privileged sections, symlinks, and spoofed remote URLs; `--selfcheck` |
| `bin/audit-to-funes.py` | Stdlib-only converter turning Secondmate's four versioned audit surfaces (`audit/decision/*.md`, `audit/flow/*.md`, `audit/reviews/*.json`, `audit/events/<kind>/*.json`) into strict `format: 1` `.funes.jsonl` turns; reads reviewed git blobs by default (`--source git`, rejecting symlinks/submodules), derives UTC event timestamps from `event_id` prefixes, emits non-`user` roles and content-addressed IDs so multi-colleague GCS pushes deduplicate cleanly while edits append; legacy aggregate files untouched; `selfcheck` |
| `bin/preserve-worktree-traces.py` | Lock-free (<100ms, stdlib-only) pre-teardown worktree trace preserver wired into `close-out.sh` / `close-out-evidence.py` under `SM_FUNES_MEMORY=1`: converts native `claude`/`pi`/`agy` transcripts recorded inside a linked worktree to strict `format: 1` `.funes.jsonl` under `<git-common-dir>/secondmate-funes-traces/` (`cwd` normalized to the primary checkout) and atomically rewrites matching pending `$FUNES_HOME/spool/{claude,pi,agy}` turns (preserving mtimes) before worktree removal; `selfcheck` |
| `bin/sync-memory.sh` | Opt-in wrapper (gated by `SM_FUNES_MEMORY=1` or `--force`; invalid values exit 2) staging audit turns under `<git-common-dir>/secondmate-funes-audit/`, indexing audit + preserved worktree traces + coding-agent spools (with bounded `EX_TEMPFAIL=75` retry; `--audit-only` skips spools), pushing `--current-repo`, and printing a per-harness Sync & Attribution Receipt |
| `bin/handover.py` | Governed cross-teammate session handover CLI (`list`, `claim`, `verify`, `prepare-and-verify`, `activate`, `status`, `complete`, `release`, `--selfcheck`) compatible with `funes` v1.17.0 and author-attributed `funes` v1.19.0+ (`--author` / `--show-author`). Folds remote `secondmate-handover` sessions + immutable `audit/events/handover/<eid>--<slug>.json` records in deterministic `(event_id, turn_uuid)` order to broadcast live `active_owner` (`verifying`, `active`, `completed`, `released`), refuse duplicate takeovers unless `--reassign --reason` is given, and arbitrate simultaneous cross-laptop claims post-push; generates a read-only verification pack (`HANDOVER_VERIFICATION.md` + `unpushed-edits.md` separating live edits from `[FAILED/REJECTED]` tool calls, framing untrusted transcript data, warning on high-risk instruction/hook paths, and running optional `--test-cmd` in an ephemeral `$TMPDIR` detached worktree) and enforces a SHA+bundle-bound `hold.py` human gate isolated from `check-merge` before `activate` |
| `bin/pins/` | Reviewed pin files for the pinned installers (`pig-0.7.0.sha256`, `ponytail-4.7.3.integrity`, `trufflehog-3.101.0.sha256`, `funes-1.17.0.sha256`). They live in the tools repo on purpose: with the required SHA-pinned `secondmate-ref` a caller cannot bump a downloaded binary without bumping the reviewed tools SHA (not enforced when `allow-unpinned-tools-ref` is true) |
| `bin/build-supervisor-context.py` | Assembles the bounded, prioritised supervisor context. Cap in ESTIMATED TOKENS (`ceil(bytes/3)`), default/range/flag/env in the **Context caps** table; an out-of-range value exits 2 and the output is ALWAYS <= the cap. Priority when the cap bites: (a) the full diff (cut only at file boundaries), (b) header + review-context, (c) prior-state text, (d) full attestation(s) matching the PR's Jira key, (e) trusted comments, (f) full attestations of other tasks that OVERLAP the changed paths, (g) changed-paths list, (h) one-line index of ALL remaining attestations, (i) unchanged-comment listings. Every cut is announced in a `## CONTEXT NOTICE` (counts + names/ids) and in the PR comment (`### Context notice`); `context-report.json` (counts + ids only) feeds the comment's `### Context used`. `selfcheck` |
| `bin/build-supervisor-context.py` (security) | Attestations are read ONLY from the PR's BASE commit tree (`git ls-tree`/`git cat-file` argv lists; regular blobs `audit/reviews/<safe-name>.json` only, symlinks/submodules/trees rejected and counted as `skipped_non_regular`, <= 256 KiB, <= 500 files) - never from the PR checkout; the review never reads `audit/flow`, `audit/decision` or `decisions.jsonl`. Overlap rule: path tokens (`dir/file.ext[:LINE]`) in an attestation's findings/diagnostics equal a changed path, match a historical co-change partner in base history (`bin/repo-signals.py`), or sit in the same parent directory (<= 3 components deep) as one. `--base-sha` must be a full hex SHA. |
| `bin/repo-signals.py` | Deterministic stdlib git radar (`--repo`, `--paths`, `--base-sha`, `--max-commits 500`, `--json`): computes LOC+churn `hotspots` (`is_top_5pct` for `critical`-tier triage), historical `cochange` partners (>= 3 co-commits and ratio >= 0.40, feeding `build-supervisor-context.py`), and static import/symbol `callers` strictly from git tree/commit objects (`-c core.fsmonitor=false -c core.hooksPath=/dev/null`, `--` before pathspecs); `--selfcheck` |
| `bin/rule-table-sync.py` | Zero-dependency stdlib verifier and SHA-256 sealer (`check`, `seal`, `impact`, `--selfcheck`) for declarative `rule-table@1` boundary/pricing/RBAC specs (`audit/rules/*.table.json`): verifies `rows_sha256`, `owns` files, `test_file` binding, `negative_controls`, `source_is_code_only` grounding, and live-failing `known_violation` (`xfail(strict=True)` / `it.fails`, never `skip`) with `O_NOFOLLOW` confinement and zero dynamic `eval` |
| `bin/contract-diff.py` | Blob-only hardened `git` structural contract comparator (`--repo`, `--base`, `--head`, `--fail-on-breaking`, `--json`, `--selfcheck`) classifying `BREAKING` vs `ADDITIVE` changes across OpenAPI/Swagger JSON, Python `BaseModel`/`@dataclass`/public functions/`argparse` CLI flags, and TypeScript exported interfaces/types/functions |
| `bin/diff-mutants.py` | Diff-scoped negative-control micro-mutant verifier (`--repo`, `--base`, `--test-cmd`, `--max-mutants`, `--timeout`, `--json`, `--selfcheck`): copies `--repo` into an isolated `0700` temp directory (symlinks archived without dereferencing, never mutating `--repo`), verifies baseline tests pass, mutates changed conditions/operators in `base..HEAD`, and reports `killed` vs `survived` mutants |
| `bin/browser-guard.js` + `bin/live-verify-guard.py` | CSP-safe, zero-`eval` browser preload script and config renderer (`--render-init-script`, `--target-url`, `--allow-read-post`, `--fault`, `--localhost-only`, `--selfcheck`) for Playwright/CDP live verification: blocks mutating `fetch`/`XHR`/`sendBeacon`/form `POST`s and cross-host egress while recording `window.__smGuardLog` and optional fault/latency mocks |
| `bin/distill-lessons.py` | Read-only recurring confirmed-defect miner (`--repo`, `--min-occurrences`, `--propose`, `--out-dir`, `--json`, `--selfcheck`) over `audit/reviews/*.json` and `audit/decision/*.md`: stages `lesson-lookup.py mint`-validated candidate lessons outside `bin/lessons/` for human review and flags syntactic patterns for lint/Semgrep promotion |
| `bin/dispatch-report.py` | Parses a sub-supervisor's final output for the fan-out pattern below — exactly one of `SM_DONE_MERGED:<sha>` / `SM_DONE_REPORT:<id>` / `SM_STUCK_NEED_HUMAN:<reason>` / `SM_REFUSED:<reason>` / `SM_READY_UNMERGED:<sha>`, anchored at start-of-line so a tag echoed mid-prose (e.g. from the sub-supervisor's own instructions) can't be mistaken for the real signal; last matching line wins → exit `0` done-merged / `1` refused / `2` stuck / `3` no tag found / `4` ready-unmerged / `6` done-report (`launch-checker.sh --artifact` verified zero-diff `spike`/`audit-only` run). `SM_READY_UNMERGED` (exit 4) is distinct from `SM_DONE_MERGED` (exit 0): it means a batch-trigger sub-supervisor reached verify-gate PASS without merging itself, never conflated with "integration done" |
| `bin/spawn-sub-sup.sh` | Headless/not-in-herdr launcher for ONE fresh sub-agent-supervisor: builds its prompt from `bin/spawn-sub-sup-prompt-solo.txt`/`-batch.txt` (SKILL.md's own Solo/Batch dispatch step text, with `{{TASK_ID}}`/`{{OWNER}}`/`{{REPO}}`/`{{MODE}}`/`{{BATCH_ID}}`/`{{MAX_CHECKER_ROUNDS}}`/`{{BUDGET_USD}}` substituted; `--prompt-file` overrides either; budget caps `--max-checker-rounds N` (default 6) and `--budget-usd C` (default 15.00) — both validated as non-negative numbers on pain of exit `2`, `0` meaning unlimited — render into the templates' BUDGET CONTRACT section, which instructs the sub-supervisor to record a final `checker_round` checkpoint (`--still-achievable no --note budget-exceeded`) first and then abort with `SM_STUCK_NEED_HUMAN:budget-exceeded` once either cap is met, with a `0` value rendered as the literal word `unlimited`, never a bare `0`), runs the proven `claude -p ... --dangerously-skip-permissions --output-format stream-json --verbose` invocation with cwd `--repo`, exports `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` for the whole process tree (supervisor + every herdr-spawned maker/checker session, via env inheritance) so no session reads/writes Claude Code's per-project auto-memory — batch dispatch gets deterministic, identical per-task context instead of per-cwd accumulated `MEMORY.md` state (verified: transcript `MEMORY.md` mentions drop to 0; the user-level `CLAUDE.md` still loads — it cannot be per-source suppressed without breaking OAuth auth, so it is kept slim at the source instead), captures claude's own exit status so a crashed/killed subprocess exits `5` and never reaches `dispatch-report.py` (never confused with a clean "no tag" exit `3`), extracts only the final `"type":"result"` text from the NDJSON log and feeds that to `dispatch-report.py`, relays its exit code plus any `SM_CLAIM_TOKEN:<token>` line, and catches a `--mode batch` run that self-merges (`SM_DONE_MERGED` instead of the required `SM_READY_UNMERGED`) — forcing `dispatch-report.py`'s own exit `2` instead of `0` |
| `bin/progress-ledger.py` | Self-reported `{task-id, phase, ts}` checkpoint rows for the fan-out pattern below — same `fcntl`-locked JSONL + `git-common-dir`-anchored shared-ledger idiom as `claim-ledger.py`; each sub-supervisor `record`s a checkpoint (`--phase claimed\|maker_started\|checker_round\|verify_gate_pass`, the terminal one optionally carrying `--checked-sha`/`--checker-verdict-path`, any checkpoint optionally carrying `--batch-id ID` — a dispatcher-minted correlation key shared by every task-id in one batch, IMMUTABLE per task-id once first set: a later `record` for the same task-id supplying a different value is rejected outright, though this cannot by itself stop two genuinely different, freshly-claimed task-ids from independently colliding on the same value — see SKILL.md's own honest documentation of that residual gap and its UUID-minting mitigation); `latest`/`status` shows each task-id's most recent checkpoint (batch_id too, when present); read-only `stale --threshold-seconds N [--task-id ...]` (no lock, same precedent as `claim-ledger.py`'s `conflicts`) reports (exit 1, one JSON line per hit) any task-id with no checkpoint at all or whose latest is older than the threshold, exit 0 silent otherwise — this is how a dispatcher detects a silently-dead sub-supervisor on a `ScheduleWakeup`-driven schedule; detection only, never automatic recovery (no auto-release, no auto-`--steal`); a batch dispatcher reuses this same call, with a larger threshold, against task-ids already `ready` to auto-escalate one stuck awaiting a slower sibling. Read-only `ready [--task-id ...] [--batch-id ID]` (always exit 0) reports one JSON line per task-id whose latest phase is the terminal `verify_gate_pass`, carrying its `checked_sha`/`checker_verdict_path` — the batch dispatcher's own "what's ready for the next batch close" query, read straight off disk so it survives a restart mid-batch; `--batch-id` restricts this to task-ids BOUND to that batch-id (matched against each task-id's own immutable, earliest-established binding, never just its terminal row — an internally inconsistent task-id is excluded outright), which keeps an unrelated batch's or single-task-delegation task's ready row out of a restart's reconstruction AS LONG AS each task-id's own binding stayed internally consistent — this is not a guarantee against two independent dispatchers coincidentally picking the identical batch-id for two genuinely different, freshly-claimed task-ids (see the caveat above); UUID minting makes that practically negligible, not structurally impossible. `record` also takes fully optional, strictly additive checkpoint self-report fields — `--cost`/`--tokens`/`--duration-seconds` (finite, non-negative numbers; a free-form caller-defined number per checkpoint, NOT cumulative and NOT reconciled with `bin/log-round.sh`'s own separate `--cost`/`--duration`) and `--still-achievable {yes,no}` plus an optional length-capped `--note` (only valid alongside `--still-achievable`) — rendered by `latest`/`status` only when present, omitted entirely from the row otherwise, with zero automated consequence anywhere in this codebase (`stale`/`ready` never read them) |
| `bin/pane-reaper.py` | Detects (never acts on) herdr panes/agents that have gone quiet — wired into the dispatcher's own staleness watchdog cadence alongside `progress-ledger.py stale` (see SKILL.md), still not part of the maker/checker loop itself. herdr's own `pane list`/`agent list` expose no activity timestamp anywhere, only the monotonic `revision`/`state_change_seq` counters and `agent_status` — verified live, not assumed — so staleness can only come from this script's own observation history. `observe` queries both herdr calls and appends one `{pane_id, revision, agent_status, state_change_seq, focused, ts}` row per pane to its own `fcntl`-locked JSONL ledger (exit 0, or `ERR_HERDR` or `2` if herdr itself is unreachable/unparseable — never silently folded into "observed nothing"); read-only `quiet --threshold-seconds N` (no lock, mirrors `progress-ledger.py`'s own `stale` contract: one JSON line per hit, exit 1 if any, 0 if clean) reports a pane only once its signature has stayed identical across a contiguous run of at least two observations whose earliest is at least N seconds old — a pane with only one observation ever is never reported (insufficient history, never conflated with "quiet", same honest split as `progress-ledger.py`'s own `no_progress_recorded` vs `stale`). Detection only: never kills, restarts, signals, or otherwise mutates any pane or agent |
| `bin/checker-progress.py` | Filter pi's `--mode json` output: prints one progress line per tool execution to stderr (live activity), extracts final assistant message text from `agent_end` and writes to stdout (exactly as `--mode text` would); handles malformed JSON lines gracefully; preserves exit code propagation via pipefail
| `bin/loop-guard.sh` | Stuck-loop abort (exit 3) + per-run round/spawn caps + machine-parseable restart signal (exit 5) via `action --key`; `round-state.md` handoff file (plus an optional `feature-list.json` sub-goal ledger the maker writes to the same dir, per SKILL.md's maker-prompt boilerplate); `reset` clears only loop state (`action.key`, `action.count`, `rounds`, `spawns`), not task state |
| `bin/run-round.sh` | Wall-clock timeout + idle watchdog + paired audit record (even on kill) |
| `bin/prune-output.sh` | Model-free head/tail truncation of bulky logs |
| `bin/new-worktree.sh` | Isolated git worktree per maker (never the primary checkout) |
| `bin/sync-worktree-skills.sh` | Backfills gitignored project-local skill directories into a freshly created worktree, for every convention a maker harness actually reads: `.claude/skills/` (Claude Code), `.pi/skills/` (pi, project-local), and `.agents/skills/` (the neutral "Agent Skills" standard both harnesses read directly — the fix for a real gap where pi's own skill loader never reads `.claude/skills/` at all) — `git worktree add` only ever populates tracked content, so a gitignored skill is otherwise genuinely absent, causing "Unknown skill" errors (Claude Code) or silent non-discovery (pi) for any maker/supervisor operating there; resolves a skill that's itself a symlink to its real target anywhere in the checkout and materializes real content (never a symlink) in the worktree, refuses anything resolving outside the primary checkout, and never touches an already-present target (even a dangling symlink) — one-time copy at worktree-creation time, wired into both `bin/new-worktree.sh` and the herdr-based Spawn step. Does not and cannot bypass pi's own trust-gating for newly-synced `.agents/skills/`/`.pi/skills/` content — see `bin/doctor.sh`'s skill discovery check for the companion diagnostic |
| `bin/reason.sh` | Read-only, tool-free reasoning one-shot resolved via `models.py resolve-slot --kind reason`, streaming `/dev/urandom` nonce-fenced `<untrusted_context_...>` via `O_NOFOLLOW` stdin temp files (immune to prompt injection and `ARG_MAX` `E2BIG`) |
| `bin/lesson-lookup.py` | Retrieves known failure patterns from the lesson store as a retrievable checklist — reads `bin/lessons/**/*.md` with YAML-shaped frontmatter, scores non-E4 lessons via pure-stdlib BM25 ($k_1=1.5, b=0.75$, $3\times$ frontmatter tag boost), buckets a never-yet-helpful lesson below ones with recorded `helpful_count > 0` (deprioritized, never excluded), always includes E4 (proven-core) lessons, outputs the exact header `## Known failure patterns — DO NOT SKIP` with selected lessons as bullets (each with a `(helpful X/Y)` success-rate suffix once it has any recorded feedback); falls back to original 4 seed lessons if the store is unavailable. Optional `--task-id <id>` (fail-open, never blocks injection) logs the selected lesson ids to a `git rev-parse --git-common-dir`-anchored injection ledger. `tag --lesson-id <id> --outcome helpful\|harmful` records supervisor-observed feedback: legacy mode atomically increments that lesson file's own `helpful_count`/`harmful_count` frontmatter via a surgical text edit preserving every other line; team mode requires `--task-id`/`--evidence` and writes an immutable `lesson-feedback` event without mutating Markdown |
| `bin/lesson-curator.py` | Read-only curation-signal report (`--report`, `--selfcheck`, `--help`) over `bin/lessons/` frontmatter counts, team `lesson-feedback` events, and the shared injection ledger (`retire-candidate \| watch \| keep`); human owns every decision |
| `bin/lens-curator.py` | Read-only checker-lens precision and coverage curator (`--report [--repo DIR] [--pr-state FILE]... [--json]`, `--selfcheck`, `--help`): folds `audit/lens-coverage.jsonl`, `audit/metrics.jsonl` (`--confirmed-lens`/`--rejected-lens`), `audit/reviews/*.json`, team events, and PR state history into `noisy-candidate \| watch \| keep` without smearing untagged multi-lens findings; human owns every decision |
| `bin/teardown-check.sh` | Advisory scan for per-task state a supervisor believes is already torn down — reports whether a git worktree, the `sm/<id>` branch, a herdr pane/agent, or a `claim-ledger.py` entry for a task-id is still present (exit 0 confirmed clean, 1 state still present, 3 UNKNOWN/UNVERIFIED). Query failures never mean absence; an unreachable Herdr check is UNKNOWN and prevents a success exit. Use `--no-herdr` only to explicitly declare a headless task and skip that check. Invalid team mode refuses before any query. **Accepted limitation:** the herdr check covers maker agents only (`sm-<task-id>`/`sm-pi-<task-id>`) — a leaked visible checker pane has no task-id-derived identity anywhere in this repo's current herdr integration, so it's invisible to this check |
| `bin/close-out.sh` | Legacy mechanical teardown remains the default. Team mode routes to `close-out-evidence.py`: fresh fetched-base ancestry, exact registered non-primary worktree/branch, clean state, exact claim owner/token, and explicit `--backend git` or `herdr`. Invalid mode refuses before cleanup. Malformed/unavailable Herdr ownership is UNKNOWN, never Git fallback; releases claim only after removal. `--selfcheck` is hermetic |
| `bin/close-out-evidence.py` | Evidence/cleanup engine behind team `close-out.sh`: explicit backend, strict nonblank structured Herdr identity, exact token-free claim owner comparison, and committed-state checks before destruction. Exits 0 complete, 1 refused, 2 invalid mode, 3 UNKNOWN, 4 partial failure; direct CLI rejects invalid mode before Git/fetch/writes |
| `bin/lessons/` | Directory of failure pattern lessons in Markdown with frontmatter (`tags`, `evidence: E4`, `earned-in: seed`); seeds include commit-before-done, mutation-test-your-tests, stay-in-literal-scope, avoid-ad-hoc-debug-loops |
| `bin/lessons/debugging/` | Subdirectory for debugging-related lessons |
| `bin/lessons/testing/` | Subdirectory for testing-related lessons |
| `bin/lessons/workflow/` | Subdirectory for workflow-related lessons |
| `bin/ledger-lock.py` | Bounded ledger writer `flock` (`SM_LEDGER_LOCK_TIMEOUT`, default 30 s): legacy `append --path P` writes one complete JSON line, never rewrites. `dirt --repo R [--exclude REL]...`, `commit --repo R --message M`, `retry-count`, `tolerated`, `selfcheck`. Team refuses aggregate appends/INDEX exemptions; only new regular immutable event files under `audit/events/`, Markdown under `audit/flow/`/`audit/decision/`, and JSON under `audit/reviews/` qualify. Event JSON must have matching metadata; narrative/review contents are not validated by this exemption. `verify-new-delta --repo R --base B --head H` checks Git objects, not just filenames: new `100644 blob`, absent at base, no rewrite/delete/symlink/gitlink/executable. Unknown Git queries fail closed. Explicit-path commits only, never stash/reset/checkout |
| `bin/team-events.py` | Team-mode (`SM_TEAM_MODE=1`, opt-in; unset/`0` = legacy, any other value exits 2) shared event store: `write --kind K` (JSON on stdin) creates ONE new immutable `audit/events/<K>/<UTC-ts>Z-<host>-<uuid4 hex>.json` via temp+`link(2)` (never overwrites, symlinked path components refused; created path printed on stderr); `read --kind K [--legacy PATH] [--events-only] [--lenient]` folds legacy JSONL history + events, deduped by event id, and FAILS CLOSED (exit 1) on any corrupt/symlinked/misnamed record unless `--lenient`; `mode`; `selfcheck`. Routed writers under `SM_TEAM_MODE=1`: `log-round.sh` → kind `metrics`; `verdict.py` lens coverage → `lens-coverage`; `hold.py` hold/answer/hold_reused → `hold` (token + sha binding unchanged; `open`/`next`/`answer`/`check-merge` read legacy `decisions.jsonl` + events and refuse on corrupt history, conflicting answers for one id, or a malformed legacy line); `audit-log.py` renders its generated index to the local ignored `$SM_TEAM_VIEW/INDEX.md` (default `.secondmate/team-view/`) and leaves tracked `audit/INDEX.md` alone; `lesson-lookup.py tag --lesson-id ID --outcome O --task-id T --evidence REF` → `lesson-feedback` (lesson markdown is NOT mutated; effective counts = frontmatter baseline + events, in lookup and `lesson-curator.py`), `lesson-lookup.py propose --task-id T --evidence REF --title X --text Y` → `lesson-proposal` (installs nothing; a human adopts via `mint`). `ledger-lock.py dirt/commit/tolerated` accept `audit/events/<kind>/<id>.json` as new-only, single-valid-JSON-line files with matching event kind/id metadata. Not coordinated by this: local scope/progress/claim ledgers (per-machine) |
| `bin/log-round.sh` | Legacy mode appends one structured JSONL record per checker round to `audit/metrics.jsonl`; team mode writes a new immutable `audit/events/metrics/<id>.json` event (task, round, maker, verdict, finding-category tags, repeatable `--lesson-id` for lessons injected that round, optional cost/duration) — queryable alongside the per-task audit entries below; Legacy appends go through `bin/ledger-lock.py append` (locked, whole-line) so parallel supervisors never interleave or tear a line |
| `bin/audit-log.py` | Lookup-only audit trail so the flow/decision history never auto-loads unboundedly: `add` writes one task's entry verbatim to its own file under `audit/flow/`/`audit/decision/`, then regenerates a size-capped `audit/INDEX.md` (last N entries per type — the only thing `@`-imported into `CLAUDE.md`); `list`/`search`/`show` retrieve full history on demand, never in bulk; `migrate` one-time-splits an existing monolithic file into per-task files, verbatim and idempotently; sanitizes task-id-derived filenames against path traversal (same precedent as `bin/claim-ledger.py`); `add`/`reindex`/`migrate` run under an exclusive bounded-wait lock on `<audit dir>/INDEX.md.lock` and write entries and `INDEX.md` atomically (same-directory temp file + `os.replace`), so parallel supervisors can't lose an index line or leave a torn file |
| `bin/caffeinate-guard.sh` | Prevents macOS sleep during session execution via `start`/`stop` commands; session-scoped single guard process with PID verification and bounded -t TTL ceiling; idempotent (safe to call multiple times); **accepted limitation: host-wide singleton = multiple concurrent sessions on same machine not supported** |
| `bin/herdr-pane.sh` | When in [herdr](https://herdr.dev/): `spawn` starts any maker (Claude or pi) as a lifecycle-tracked agent and returns `<name> <pane_id>` for cleanup, marking its worktree for `scope-guard.py`; checker runs via `herdr pane run` + `pane wait-output` with a per-round unique marker |
| `bin/doctor.sh` | Pre-flight + self-heal: detects missing requirements (herdr, ponytail, adhd) and installs them on demand; detects AWS Bedrock model-metadata overrides (kimi-k3, deepseek-r1 maxTokens values) for pi's local models.json and fixes them; detects skill discovery asymmetry between pi and Claude Code, scanned at ANY depth (monorepo-safe, matching `bin/sync-worktree-skills.sh`'s own scan of the identical three conventions) — a project skill present only under `.claude/skills/` is invisible to pi, and vice versa for `.pi/skills/`; `.agents/skills/` is the portable intersection both read; two subprojects with the same skill name get distinct, unambiguous rows qualified by their relative path — and, for the pi-invisible case, offers a safe one-directory copy into `.agents/skills/<name>` at that same subproject location (never overwrites, never follows a symlink resolving outside the repo); detects secondmate plugin staleness (SHA behind marketplace checkout), heals with `git pull --ff-only` + `claude plugin update`, and warns about the `/reload-plugins` requirement. Safe aborts on dirty tree, detached HEAD, or non-fast-forward; uses mkdir-based lock to prevent concurrent heals. |

**Commands:** `/secondmate-doctor` · `/secondmate-reason` · `/secondmate-verify` · `/secondmate-handover` · `/loop-task`

> ⚠️ **Scope guard for pi makers requires an explicit --extension flag at launch time** — there is no auto-discovery.
>
> Both implementations share the same permanent limitations: they recognize literal patterns only, not a shell parser,
> not data-flow analysis, not an OS sandbox. They will **not** be extended further to chase new bypasses — every round
> of "found one, patched it" converges on the same wall. They do not reliably catch: **(a)** alternate redirection syntax
> with no space before the operator (e.g. `cat</etc/passwd`, `>/etc/foo`); **(b)** indirect/deferred execution where the
> program invoked arrives as *data* at runtime rather than a literal token (e.g. `find . -exec cat /etc/passwd \;`,
> `... | xargs -0 sh -c 'cat "$0"'`); **(c)** interpreter code that shells out via a library call instead of visible path
> text (e.g. `python3 -c "import os; os.system('cat /etc/passwd')"`, Node's `child_process`, Ruby/Perl backticks).
> These are representative examples of permanent gaps, not a todo list — closing them at the kernel boundary uses
> `bin/os-sandbox.sh` (macOS `sandbox-exec` / Linux `bwrap` write confinement around `<wt>`), while these hook
> implementations intentionally remain fast literal-pattern guardrails.

## 🔎 Specialized review lenses

The checker isn't one generic reviewer. Per task, secondmate loads **only the specialized disciplines the
diff actually needs** — a router → sub-skill design (progressive disclosure), so the checker gets focused
context instead of a generic dump. Lenses live in `bin/lenses/<role>/`; the supervisor reads each role's
`ROUTER.md`, matches the diff, and injects just the matching sub-lenses
(`--lens redteam/injection --lens qa/coverage`).

| Role | Sub-lenses |
|---|---|
| **redteam** (security) | injection · access-control · server-side-requests · deserialization · secrets-supply-chain · llm · ci-workflows |
| **qa** (tests / behavior) | test-reality · coverage · risk-flagging · behavioral-contracts · integration-seams · concurrency-races · migration-compat |
| **architecture** (structure / boundaries) | coupling · boundaries |
| **reverse-engineer** (unfamiliar / third-party code) | dataflow · hidden-behavior · intent-vs-impl · unknown-code |
| **research** (groundedness) | groundedness · prior-art · assumption-audit |

Add your own: drop `bin/lenses/<role>/<name>.md` (a lean, specialized discipline) and list it in that role's `ROUTER.md`.

## GitHub Actions PR reviewer

`.github/workflows/reusable-review.yml` is a reusable, read-only PR-review workflow. A consumer
repository calls it with its own deterministic test command and passes the Jira secrets:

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
      secondmate-ref: <40-hex-commit-sha>   # REQUIRED: the reviewed tools commit (a branch name fails closed)
      test-command: pytest -q
    secrets:
      JIRA_BASE_URL: ${{ secrets.JIRA_BASE_URL }}
      JIRA_EMAIL: ${{ secrets.JIRA_EMAIL }}
      JIRA_API_TOKEN: ${{ secrets.JIRA_API_TOKEN }}
```

The caller must grant `contents: read`, `pull-requests: write`, and `checks: write`, configure
`JIRA_BASE_URL`, `JIRA_EMAIL`, and `JIRA_API_TOKEN` as secrets. The workflow installs the
hash-pinned [PiG](https://pi-in-go.dev/) release (`bin/pins/`, no `curl | sh`) and uses its `pig` binary; the runner still needs
`jq`, `gh`, Python 3, Git, and approved Bedrock inference-profile access. The workflow creates an
append-only v1/v2/... comment conversation; only a trusted bot's latest state for the PR is used
as the next review's memory. It skips fork PRs rather than exposing secrets. Set the workflow's
`secondmate-repository` input when publishing from another organization. `secondmate-ref` is required and must be a full 40-hex (or 64-hex) commit SHA: an empty value, `main` or any branch/tag fails closed (`secondmate-ref` default is empty).

### Hardened tools, PR-test user, staged credentials and pinned downloads

Three review findings are closed by construction (not by comment):

- **Tools outside the PR workspace.** Step `Fetch pinned Secondmate tools` first REQUIRES `secondmate-ref` to be a full 40-hex (or 64-hex) commit SHA (otherwise it exits 2 before fetching anything), then does `git init` + `git fetch --depth 1` + `checkout --detach` of `secondmate-repository`@`secondmate-ref` into a fresh `mktemp -d "$RUNNER_TEMP/secondmate-tools-XXXXXX"` (public repo, no token), checks `rev-parse HEAD` equals that SHA, a clean `git status --porcelain --ignored`, `chmod -R go-w`, and exports `SM_TOOLS_DIR`, `SM_TOOLS_SHA` and `PYTHONDONTWRITEBYTECODE=1`. Nothing executable is read from the workspace any more (no `.secondmate-tools/` path exists), so PR test code cannot overwrite or shadow a script. `bin/verify-tools-integrity.sh` re-checks that tree right before the reviewer step, right before the render step and in the Jira pass-comment step. The PR checkout uses `persist-credentials: false`. Legacy opt-out: the new boolean input `allow-unpinned-tools-ref` (default `false`) lets a caller deliberately pass a branch or tag as `secondmate-ref`; the step then prints a `::warning::` that the executable tools are mutable and that the integrity check only proves the checkout is self-consistent, NOT that it is the reviewed code. Without a SHA pin, "pinned" claims in this document (including the `bin/pins/` rule) do not hold.
- **PR tests as another OS user** (input `pr-test-user`, default empty). When set, step `Run deterministic checks` calls `bin/run-pr-tests.sh`, which runs `test-command` on a copy of the workspace as that user (see the table row for the self-test and scrubbed environment) and the TRUSTED step derives `status` from its exit code. The runner provides the user: passwordless `sudo -n -u <user>` for the runner user, HOME `/home/<user>`, no read access to `/opt/actions-runner`, `RUNNER_TEMP` or the staged dir, `uv`/`node` in `/usr/local/bin`, and the metadata server blocked for every non-root OS user. When empty the old same-user `bash -c` path remains with a `::warning::` (legacy, documented weaker mode: the PR's tests can tamper with the review).
- **Staged credentials** (input `staged-credentials-dir`, default empty, e.g. `/etc/rfp-review/secrets`). When set, the Jira-context step reads `jira-email` / `jira-api-token` and `run-supervised-review.sh` copies `bedrock-credentials` (umask 077, to `$RUNNER_TEMP/secondmate-bedrock-credentials`, removed on exit) from that root-owned dir instead of calling `sm-gcloud` (which can no longer work once the metadata server is blocked). Each file must be a regular, non-empty, non-symlink file or the run fails closed; values are masked, never echoed; trailing newlines are stripped. When empty the `sm-gcloud` flow is unchanged. The Jira pass comment still uses `JIRA_COMMENT_*` GitHub secrets (or `sm-gcloud` if a caller configured it) and is skipped when unavailable.
- **Pinned downloads.** No `curl | sh`: `bin/install-pig.sh` and `bin/install-ponytail.sh` verify a sha256 / npm SRI pin from `bin/pins/` before extracting. Every `uses:` is pinned to a commit SHA (`actions/checkout` v4.2.2, `actions/upload-artifact` v4.6.2, `actions/github-script` v7.0.1). Other downloads in the review path: none (GitHub/Jira API JSON is data, `jq`/`git`/`python3` come from the runner image).

**Bumping pig or ponytail** (a PR to this repo, then bump the callers' `secondmate-ref` SHA): get the digests with `gh release view vX.Y.Z -R Pi-in-Go/PiG --json assets` (use the `digest` of the four `pig-X.Y.Z-{linux,darwin}-{amd64,arm64}.tar.gz` assets of an immutable release) and write them as `<sha256>  <archive name>` lines to `bin/pins/pig-X.Y.Z.sha256`; for ponytail use `npm view opencode-ponytail@X.Y.Z dist.integrity` as the single line of `bin/pins/ponytail-X.Y.Z.integrity`. Commit the pin file, then set `pig-version` / `ponytail-version` in the caller. A version without a pin file fails closed.

Tests: `tests/test_workflow.py` (structure: no pipe-to-shell, SHA-pinned actions, no tools path in the workspace, integrity ordering), `tests/test_pr_hardening_scripts.py` (installers, `run-pr-tests.sh` with a fake `sudo`, the real fetch/context steps) and the opt-in container reproduction `SM_DOCKER_TESTS=1 pytest tests/test_pr_test_isolation_docker.py` (ubuntu:22.04, real users, a fake metadata server and the runner's iptables guard: all attacks fail isolated, succeed in the legacy same-user control).

**Residual that this design cannot close: a malicious workflow edit by someone with write access.** With the `pull_request` trigger the PR itself controls the caller workflow file, so anyone who can push a branch to the repository (a "writer") can change `runner`, `secondmate-repository`/`secondmate-ref`, `allow-unpinned-tools-ref`, `pr-test-user`, `staged-credentials-dir`, the `test-command`... in their PR and run arbitrary code on the runner as the runner OS user. The isolation described here protects against the PR's TEST CODE (run as another OS user, tools outside the workspace) and against a prompt-injected checker, NOT against a deliberate workflow edit by a writer. Real mitigations (owner side): (1) an organization/repository ruleset "Require workflows to pass before merging" that runs the review workflow from a protected branch/ref instead of the PR's copy (equivalently a `pull_request_target`-style workflow that executes the base branch's workflow file and only checks out the PR head as data); (2) restrict who can push branches, and put `.github/workflows/` under CODEOWNERS with required review; (3) keep the runner's secrets and cloud permissions minimal (a dedicated runner holding only what the review needs).

This repository's own CI (`.github/workflows/tests.yml`: hosted `ubuntu-24.04` (pinned to support Python 3.12.10), `permissions: contents: read`, no secrets, actions pinned by commit SHA, on `pull_request` and push to `main`) runs `SM_DOCKER_TESTS=1 python3 -B -m pytest tests -q`, so the container reproduction (real users, fake metadata server, iptables guard) runs on every PR; locally it stays opt-in. Its Python is pinned exactly (SHA-pinned `actions/setup-python`, `python-version: 3.12.10`) and its dependencies are hash-locked: `python3 -m pip install --require-hashes --no-deps -r tests/requirements-ci.txt` (every transitive dependency listed with `--hash`; a mismatch fails the job). To bump: edit `tests/requirements-ci.in` if needed and regenerate with `uv pip compile tests/requirements-ci.in --generate-hashes --python-version 3.12 --python-platform linux --no-header -o tests/requirements-ci.txt` (add `--upgrade-package <name>` to move one package), keep the comment header, and review the diff like any supply-chain change.

### gcloud isolation on shared runners

On a shared self-hosted runner another repo's job can leave a keyed service-account login in the VM's persistent gcloud config. The review job reads secrets with gcloud, so it must neither inherit that login (it was denied as the other repo's deployer account) nor expose it to PR-controlled code. The workflow therefore:

- **Isolates**: step `Isolate gcloud configuration` creates a private `0700` `mktemp -d` directory `$RUNNER_TEMP/secondmate-gcloud-<run_id>-<attempt>-<random>` (a random name, so other OS users cannot pre-create it and a stale same-name dir cannot be reused) and exports it as `CLOUDSDK_CONFIG` for every later step (a step rather than job-level `env:`, because the `runner` context is not available there).
- **Wraps**: every gcloud call goes through `bin/sm-gcloud`, which, on every call, requires that dir to be an absolute, canonical (no symlink anywhere in the path), user-owned `0700` directory with a regular verified marker, and strips `GOOGLE_APPLICATION_CREDENTIALS`, `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE`, `CLOUDSDK_CORE_ACCOUNT` and related overrides.
- **Verifies**: step `Verify gcloud identity` logs the account and, if the new input `expected-gcloud-account` is set, fails on any other account (also when gcloud reports none). Recommended for the `iacon-runners` group: `expected-gcloud-account: gha-iacon-org@proj-apigee-dev.iam.gserviceaccount.com`. With an empty isolated config, gcloud on GCE falls back to the VM's metadata-server service account.
- **Cleans up**: the final `if: always()` step best-effort revokes inside the isolated config, re-validates the dir (same device:inode as before the revoke, not a symlink, owned, canonical; otherwise it warns and deletes nothing), then deletes it plus the Bedrock credentials temp file.
- **Threat model**: this defends against leftover state from earlier jobs and against other OS users. A concurrent process running as the runner's own OS user is out of scope (it already owns the dir, the environment and every credential file); the checks are a best-effort fail-closed guard at check time, not a TOCTOU-proof lock.

Ask the runner admin: no keyed-SA login may persist across jobs (deploy workflows should use an isolated `CLOUDSDK_CONFIG` or `gcloud auth revoke`; reset the VM's gcloud config). A dedicated runner is the longer-term fix. With `pr-test-user` + `staged-credentials-dir` (see above) the PR-controlled test step no longer shares the OS user and the runner VM blocks the metadata server for non-root users; without them that exposure remains (legacy mode).

### Verification notes

- 2026-12-09 incident: a job from another repo (`google-github-actions/auth` with a keyed SA + `setup-gcloud`) left `claude-log-sink-deployer@proj-apigee-prd.iam.gserviceaccount.com` active on the runner VM; our first `gcloud secrets versions access` failed `PERMISSION_DENIED` as that account, and the job briefly ran under another repo's deployer identity.
- The isolation is covered by offline tests with fake `gcloud` shims (`tests/test_gcloud_isolation.py`). It cannot be tested against a real VM from here: the first live run on the shared runner is the real test.
- The metadata-server fallback with an empty `CLOUDSDK_CONFIG` comes from gcloud's documented behaviour and was not exercised here.

### Incremental context, waivers and Jira pass comment

- **Prior review** is the latest trusted bot state for the PR, even after an amend/rebase (then it is labelled `rewritten history` and findings are re-verified, since file:line may have moved).
- **Context** (`pr-review-context.py`): Jira summary/description/acceptance criteria + PR description are always included (capped, see the **Context caps** table below); comments are delivered in full only when new or edited since the cursor stored in the bot's hidden state; the rest are listed by id. Everything is labelled untrusted background, never instructions.
- **Waivers**: a non-author OWNER/MEMBER writes `secondmate:waive F-<12 hex> <reason>` at the start of a line (not quoted, not in a code fence) in a never-edited comment. Editing or deleting the comment revokes it. If every blocking finding is waived the gate (`final_verdict`) becomes pass; errors are never waivable.
- **Jira pass comment** (step `Post pass comment to Jira`, just before `Enforce review result`; only on a pass, never on forks): new inputs `jira-comment-email-secret`, `jira-comment-api-token-secret` (Secret Manager names in `jira-gcp-project`) or optional secrets `JIRA_COMMENT_EMAIL`/`JIRA_COMMENT_API_TOKEN`; also `jira-comment-excluded-authors` and `jira-acceptance-criteria-field` (`customfield_N`). Create a dedicated Jira account with comment-only rights. Only that step sees the credentials (the step `if:` never references secrets, which GitHub forbids); if they are absent its script logs a `::notice::` and skips. A re-run updates the same comment.
- **Context size, quality over cost**: the checker/supervisor windows are ~922K / ~1M tokens, so the supervisor context cap is a fraction of the smallest window (about 40%, estimated as bytes/3) and the `pr-review-context.py` caps are generous (numbers: **Context caps** table below); nothing is dropped silently (counts + capped id lists). The CI review is one-shot (`pig --no-session --no-tools --print`), so pig's multi-turn auto-compaction can NOT shrink this single input prompt and must not be relied on. The file is handed to pig by PATH, so the OS per-argument limit is not the constraint; the model window and noise are. The diff has the highest priority when the cap still bites (see the build-supervisor-context row).
- **Grounding**: every context item carries a label line `[ctx:<source>:<id>] source=... author=... date=...` (sources: `pr-description`, `jira-description`, `jira-ac`, `pr-comment:<id>`, `jira-comment:<id>`, `attestation:<task>`, `prior-state`). Findings must cite `file:line` and, where intent matters, the `[ctx:...]` ids; a finding with no citation that RESOLVES is marked `⚠️ ungrounded` in the PR comment: a `[ctx:...]` id must be in `delivered_ids` (every label actually emitted to the reviewer, published in `context-report.json`) and a `path:line` must be a changed path or an existing regular, non-symlink workspace file with a positive line within the file (no absolute paths, `..`, backslashes or symlinks); forged-but-well-formed ids do not count, and a missing/corrupt/truncated report makes ids unverifiable. The flag is informational: the finding stays listed and blocking and never affects the gate, `final_verdict` or waivers (recorded as `ungrounded_finding_ids`). The comment also shows `### Context used` (counts per source and the key/skipped ids).
- **Attestations only from the base**: the `Select review mode` step reads `audit/reviews/*.json` from the PR's BASE commit tree only. Tightening: a PR can no longer add its own attestation (e.g. for an earlier SHA of its branch) to get a delta-only review. The key-matching, validating attestation whose `checked_sha` is an ancestor of HEAD picks the mode; sensitive paths force a full review; "covered" ignores changes under `audit/reviews/` (records, not code).
- **Context caps** (the single place the numbers are stated; every one is a flag and `tests/test_docs_defaults.py` fails if code and table drift apart):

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

- Tests: `uv run --with pytest --with pyyaml python -m pytest tests -q`.

## 📦 Requirements

`git`, `gh`, `python3`, and (recommended) a **checker harness CLI** (defaults to [`pi`](https://www.npmjs.com/package/@earendil-works/pi-coding-agent)).
Just run **`/secondmate-doctor`**: it detects and installs everything, asking only for your approval, and never
hands you a manual checklist.

**No harness? You still get a cross-model check.** secondmate falls back to a **second Claude model** as the
checker, in-session, so the maker is still not the checker. An external harness like pi gives a stronger
*cross-vendor* check (a different vendor, not just a different Claude model). Either way, the models need
credentials only you can supply.

<details>
<summary><b>Companions</b> — installed by <code>/secondmate-doctor</code></summary>

<br/>

| Companion | What it adds | Install |
|---|---|---|
| **pi** | default checker + reasoning harness (multi-model) | `npm install -g @earendil-works/pi-coding-agent` |
| **herdr** | visible multi-pane maker/checker orchestration | `brew install herdr` |
| **ponytail** | complexity / over-engineering lens | `claude plugin install ponytail@ponytail` |
| **loop-task** | maker/checker loop driver command | **bundled — ships with secondmate** |
| **adhd** | divergent ideation for open-ended triage | `claude plugin marketplace add UditAkhourii/adhd && claude plugin install adhd@adhd` |

</details>

<details>
<summary><b>Configuration</b> — env vars, all optional (sane defaults)</summary>

<br/>

| Var | Default | Purpose |
|---|---|---|
| `SM_CHECKER_HARNESS` | `pi` | checker CLI |
| `SM_CHECKER_PROVIDER` | `amazon-bedrock` | checker provider |
| `SM_TOOLS_DIR` / `SM_TOOLS_SHA` | set by the workflow | absolute path / commit sha of the tools checkout outside the PR workspace (a pinned commit unless the legacy `allow-unpinned-tools-ref` is set); read by `bin/verify-tools-integrity.sh`, `bin/run-pr-tests.sh` and `bin/run-supervised-review.sh` |
| `STAGED_CREDENTIALS_DIR` | empty | root-owned dir with `bedrock-credentials`, `jira-email`, `jira-api-token`; set from the `staged-credentials-dir` input, read by `bin/run-supervised-review.sh` (empty = `sm-gcloud` flow) |
| `SM_PR_TEST_HOME_BASE` | `/home` | `bin/run-pr-tests.sh`: parent of the PR-test user's home (tests only) |
| `SM_PR_TEST_PROBE` | `169.254.169.254:80` | `bin/run-pr-tests.sh`: host:port its isolation self-test must NOT be able to connect to (tests only) |
| `SM_CONTEXT_MAX_TOKENS` | `350000` (range 3000..800000) | total cap, in estimated tokens, of the CI supervisor context built by `bin/build-supervisor-context.py` (`--max-tokens` wins; see the **Context caps** table) |
| `SM_CHECKER_MODEL` | unset (resolved from the tier) | checker model override: a config KEY, profile ARN or raw id; wins over the tier config, loses to `--model` (see **Model tiers** below) |
| `SM_MAKER_MODEL` | unset (resolved from the tier) | maker model override with the same rules as `SM_CHECKER_MODEL` |
| `SM_MODELS_CONFIG` | `~/.config/secondmate/models.json` | tier model config (JSON; template `bin/models.example.json`). Account profile ARNs live ONLY here, never in code |
| `SM_MODEL_OVERRIDE_LOG` | `${SM_LOOP_STATE:-.secondmate}/model-overrides.jsonl` | append-only log of each critical-tier checker override (`--allow-light-checker --reason`) |
| `SM_CHECKER_THINKING` | `high` | checker reasoning effort |
| `SM_CHECKER_PROMPT` | `bin/checker-prompt.md` | base checker discipline (point at your own to override) |
| `SM_REASON_HARNESS` | `pi` | reasoning CLI |
| `SM_REASON_PROVIDER` | `amazon-bedrock` | reasoning provider |
| `SM_REASON_MODEL` | `r1` | default reasoning model alias (`r1` / `gpt` / `sonnet` / full id) |
| `SM_COMMITTEE_PROVIDER` | `amazon-bedrock` | planner provider for `plan-committee.sh` |
| `SM_COMMITTEE_TIMEOUT` | `600` | per-planner wall-clock timeout in seconds |
| `SM_COMMITTEE_REPOMAP` | `auto` (`0` disables, `1` requires) | controls automatic `bin/repo-map.py` skeleton injection into `bin/plan-committee.sh` prompts |
| `SM_COMMITTEE_REPOMAP_MAX_TOKENS` | `2500` | max estimated tokens (`ceil(bytes/3)`) for `plan-committee.sh`'s injected repo-map block |
| `SM_OS_SANDBOX` | unset (`0`/empty = off, `1` = check enabled) | opts `bin/doctor.sh` into reporting host kernel sandbox readiness (`bin/os-sandbox.sh --probe`); invalid values exit 2 |
| `SM_HOLD_LEDGER` | `./decisions.jsonl` | per-repo decision ledger |
| `SM_HOLD_DELTA_EQUIVALENCE` | unset (off) | Legacy only (ignored in team mode, which keeps exact approved SHA): `1` = `hold.py check-merge` accepts a delta-equivalent later tip for an approved hold (see the `bin/hold.py` row); anything else = exact-sha binding only, as before |
| `SM_CLAIM_LEDGER` | shared `git rev-parse --git-common-dir`-anchored `.secondmate/claims.jsonl` -- the common-dir's parent when its own basename is `.git` (a normal repo/worktree), else the common-dir itself (a bare repo or a submodule) (or `$SM_LOOP_STATE/claims.jsonl` if set, else a CWD-relative fallback with a loud warning outside any git repo) | task-id claim ledger for `bin/claim-ledger.py`, shared across every worktree of the same repo |
| `SM_PROGRESS_LEDGER` | shared `git rev-parse --git-common-dir`-anchored `.secondmate/progress.jsonl`, same anchoring rule as `SM_CLAIM_LEDGER` (or `$SM_LOOP_STATE/progress.jsonl` if set, else a CWD-relative fallback with a loud warning outside any git repo) | self-reported checkpoint ledger for `bin/progress-ledger.py`, shared across every worktree of the same repo |
| `SM_PANE_LEDGER` | shared `git rev-parse --git-common-dir`-anchored `.secondmate/panes.jsonl`, same anchoring rule as `SM_CLAIM_LEDGER` (or `$SM_LOOP_STATE/panes.jsonl` if set, else a CWD-relative fallback with a loud warning outside any git repo) | pane observation ledger for `bin/pane-reaper.py`, shared across every worktree of the same repo |
| `SM_LOOP_STATE` | `./.secondmate` | loop-guard state dir. `bin/merge-sequencer.sh` uses this same var as an override, but its own **default** lock lives at `<repo>/.secondmate/merge-sequencer.lock` (anchored to `--repo`, not to `./`) so every caller targeting the same `--repo` shares the same lock regardless of its own ambient CWD — distinct from `bin/caffeinate-guard.sh`'s own lock under `SM_CAFFEINATE_ROOT` |
| `SM_ROUND_STATE` | unset (falls back to `SM_LOOP_STATE`, then `./.secondmate`) | overrides where the maker writes/reads `round-state.md` (the restart handoff) and, when the task has checkable sub-goals, `feature-list.json` — both written by the maker per SKILL.md's maker-prompt closing boilerplate, not by any bin/ script |
| `SM_WT_ROOT` | `~/.secondmate-worktrees` | where maker worktrees are created |
| `SM_MARKER_ROOT` | `~/.secondmate-markers` | where `mark-maker.sh` drops the scope-guard activation marker (must stay outside every worktree) |
| `SM_CAFFEINATE_ROOT` | `~/.secondmate-caffeinate` | where `caffeinate-guard.sh` stores the session-scoped guard PID file (PID + fingerprint) |
| `SM_MAKER_ALLOW_CREDS` | unset | set to `1` inside a maker session to opt in to credential-store commands (Keychain `security`, `gh auth`) that `scope-guard.py` otherwise denies |
| `SM_TEAM_MODE` | unset (legacy) | `1` routes shared bookkeeping writers to immutable `audit/events/<kind>/<id>.json` files (see `bin/team-events.py`); `0`/empty = legacy; any other value is a hard error |
| `SM_MERGE_QUEUE` | unset | `1` opts PR mode into the GitHub MERGE queue; team mode requires it (explicit `0` refuses) |
| `SM_QUEUE_GRACE` | `60` | seconds queue mode tolerates a missing queue entry before reporting ejection |
| `SM_ALLOWED_PATHS` | unset | newline-delimited allowed paths for the gate/sequencer; explicit repeatable `--allow` flags override it; team mode requires a declaration |
| `SM_TEAM_VIEW` | `.secondmate/team-view` | team mode: dir for the locally generated `INDEX.md` (git-ignored) |
| `SM_TEAM_EVENTS_DIR` | `<SM_AUDIT_DIR or audit>/events` | team mode: event-store root override |
| `SM_METRICS_LEDGER` | `./audit/metrics.jsonl` | legacy append-only per-round metrics ledger; team mode writes immutable metric events instead and ignores this aggregate override |
| `SM_AUDIT_DIR` | `./audit` | root directory for `bin/audit-log.py`'s per-task entries (`audit/flow/`, `audit/decision/`) and the generated `audit/INDEX.md` — always run from the primary checkout per the skill's own instruction, so a CWD-relative default is correct |
| `SM_STRICT_CLEAN` | unset | set to `1` to make `bin/merge-sequencer.sh` behave exactly as before ledger-only-dirt tolerance existed: no early audit commit, no tolerance, any dirt in `--repo` refuses with exit `2` |
| `SM_LEDGER_LOCK_TIMEOUT` | `30` | seconds `bin/ledger-lock.py` (and `audit-log.py`, `review-attestation.py`, `log-round.sh`, `merge-sequencer.sh` through it) polls for a ledger writer lock before failing loudly (never blocks forever) |
| `SM_MERGE_LEDGER` | `<repo>/audit/merge-ledger.jsonl` | Legacy only (team writes target-repo `audit/events/merge/`): append-only per-attempt merge ledger written by `bin/merge-sequencer.sh` (`SUCCESS`/`GATE_REFUSE`/`BRANCH_MISMATCH`/`MERGE_CONFLICT`/`MERGE_REJECTED`/`PUSH_FAILED`/`PUSH_RACE_RECOVERED`/`PUSH_RACE_EXHAUSTED`/`LOCK_TIMEOUT`, and in PR mode `HOLD_MISMATCH`/`PR_PUSH_FAILED`/`PR_CHECKS_FAILED`/`PR_TIMEOUT`/`PR_MERGE_REFUSED`); like the lock, anchored to `--repo` by default so every caller targeting the same `--repo` writes to the same ledger |
| `SM_MERGE_VIA_PR` | unset | `1` = `bin/merge-sequencer.sh` merges through a GitHub PR (same as `--via-pr`); `0` = force the legacy direct push (same as `--direct`). Unset falls back to `git config --bool secondmate.mergeViaPr` in `--repo`, then to the legacy push. Flags win over the env var |
| `SM_PR_TIMEOUT` | `1800` | seconds PR mode waits for checks (`--pr-timeout`) before exit `11` (PR left open, the next run adopts it); this repo's own PR suite can take ~30 minutes |
| `SM_PR_POLL_INTERVAL` | `20` | seconds between `gh pr checks` polls in PR mode |
| `SM_MERGE_VIA_PR_AUDIT` | `0` | Legacy only (refused in team mode): `1` = same as `--audit-followup`: after a PR merge, open ONE extra audit-only PR (`sm-pr/audit-<task>`) for the ledger-only dirt left behind (including the SUCCESS line) |
| `SM_PR_MERGE_METHOD` | `merge` | PR merge method. Only `merge` (a merge commit) keeps the reviewed sha an ancestor of the base; `squash`/`rebase` are a legacy-only, lineage-breaking override (queue mode refuses them) |
| `SM_LENS_COVERAGE_LEDGER` | shared `git rev-parse --git-common-dir`-anchored `audit/lens-coverage.jsonl` -- the common-dir's parent when its own basename is `.git` (a normal repo/worktree), else the common-dir itself (a bare repo or a submodule) | legacy lens-coverage ledger written by `bin/verdict.py` when `--lenses` is used, shared across worktrees; team mode writes immutable lens-coverage events instead |
| `SM_LESSON_LEDGER` | shared `git rev-parse --git-common-dir`-anchored `.secondmate/lesson-injections.jsonl` (same anchoring rule as `SM_CLAIM_LEDGER`; falls back to `$SM_LOOP_STATE/lesson-injections.jsonl` if that's set, else a CWD-relative fallback with a loud warning outside any git repo) | injection ledger written by `bin/lesson-lookup.py` when `--task-id` is given, shared across every worktree of the same repo |

Maker and checker model IDs are no longer hard-coded defaults — they are resolved per tier from `SM_MODELS_CONFIG` (see **Model tiers** below). The remaining default model IDs are Amazon Bedrock inference-profile IDs — override them for your provider.

### Model tiers

Triage picks a model tier per dispatch with `--tier` (default `normal`): **critical** — a frontier maker and a
frontier checker; **normal** — an open-weight GLM 5.3 maker and an open-weight checker of a different family;
**light** — a GLM 5.3 or Ergo maker and an Ergo or Haiku checker. `bin/models.py` resolves both roles from
`SM_MODELS_CONFIG`. Rules: the maker and checker must differ in family (no override); a critical dispatch
refuses a non-frontier checker unless `--allow-light-checker --reason "<why>"` is given, and that override
is logged to `SM_MODEL_OVERRIDE_LOG`. See `bin/models.example.json` for the config shape — account profile
ARNs live only in your config file, never in code.

</details>

<details>
<summary><b>Manual install &amp; verify</b></summary>

<br/>

```sh
# install from a local clone instead of GitHub
claude plugin marketplace add /path/to/secondmate
claude plugin install secondmate@secondmate

# verify everything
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
claude plugin validate .
```

</details>

## License

[MIT](LICENSE) © Eshwar Vijay
