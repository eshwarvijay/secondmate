# Changelog

## 0.1.66

- Ground-up `website/` redesign (`getbb.app` × Emil Kowalski architectural aesthetic, light default + zero-flash `[data-theme="dark"]`, `oklch` monochrome palette, custom `--ease-out` / `--ease-in-out` / `--ease-drawer` motion tokens, pointer-gated `:hover` rules, and `prefers-reduced-motion` support):
  - Self-hosted `InterVariable.woff2` (`next/font/local`, `0.000` load & post-interaction CLS) and removal of `gsap`, `@gsap/react`, and build-time network fetches.
  - Asymmetric split hero with duplicated-layer `clip-path` harness tabs, fixed-height install bar with zero-CLS grid crossfade copy button, spring-smoothed `HeroSculpture`, and interruptible topology film modal.
  - Interactive 4-scenario `SupervisorStudio` with live SHA-hold simulation, theme-synced `TopologyTabs` schematics, and 1:1 pointer-scrubbed install telemetry built from `.github/clone-history.json` + `.github/badge-clones.json`.
  - Dedicated static documentation routes (`/reference/`, `/architecture/`, `/changelog/`) rendered from canonical repo markdown, plus expanded `.github/workflows/deploy-website.yml` trigger paths.

## 0.1.65

- Procedural topographic hero motion films (`assets/videos/secondmate-hero-{dark,light}.mp4`, `assets/hero-{dark,light}.gif`), Letta-style `.5`-pixel-aligned CSS-animated architecture schematics (`assets/arch-rival-loop-{dark,light}.svg`, `assets/arch-adaptive-dispatch-{dark,light}.svg`, `assets/arch-funes-memory-{dark,light}.svg` + `.mp4` motion exports), and restored top-of-README live plugin download graph (`clones-chart.svg`).

## 0.1.64

- Editorial, zero-jargon `README.md` polish (`101` lines, `~5.0 KB` — `-94.5%` from `v0.1.62`) + bespoke light/dark architectural SVGs (`assets/loop-light.svg`, `assets/loop-dark.svg`):
  - Replaced inline Mermaid clutter, rainbow shields, and internal script/enum names on the front page with monochrome `111111` badges, `<picture>` dark/light vector loop art, collapsible harness quick-starts, a concrete round-1 checker catch & SHA-bound hold transcript, and plain-English adaptive supervisor guidance, while keeping 100% of technical script/env/lens specs in `docs/REFERENCE.md`.

## 0.1.63

- Minimal aesthetic redesign of `README.md` and extraction of the complete technical reference into `docs/REFERENCE.md`:
  - Streamlined `README.md` (~91.5 KB → ~7 KB) around first-class `Claude Code`, `Antigravity (agy)`, `pi`, and `herdr` installation, the 4 adaptive supervisor routes (`Surgical`, `Research & Audit`, `Implementation [Plan-of-3 / 6-Model]`, `Session Handover`), `gate-kernel.py` post-diff risk escalation, `worker-loop-guard.py` + `loop-controller.py` Round-3 escape pivots, zero-touch `funes` auto-sync, and `eval-bench.py`.
  - Added `docs/REFERENCE.md` housing the full `bin/*` CLI & hook catalog, specialist `bin/lenses/*` matrix, `bin/models.py` tier rules (`R1`/`R2`), `SM_*` environment variable table, single-source `Context caps` table, `reusable-review.yml` CI security & pin-bumping guide, and the 67-script selfcheck verification suite.
  - Updated `CLAUDE.md`, `skills/drift-report/SKILL.md`, `docs/ARCHITECTURE.md`, and the documentation/hardening test suites (`tests/test_docs_defaults.py`, `tests/test_models_docs.py`, `tests/test_review_hardening.py`, `tests/test_workflow.py`, `tests/test_wave3_intelligence_and_safety.py`) to guard both `README.md` and `docs/REFERENCE.md`.

## 0.1.62

- Zero-env-tax automatic background memory sync (`bin/auto-sync-memory.py`, `hooks/hooks.json`, `bin/init-repo-funes.sh`, `bin/sync-memory.sh`, `bin/preserve-worktree-traces.py`, `bin/mark-maker.sh`, `bin/hold.py`, `bin/close-out.sh`, `bin/close-out-evidence.py`, `bin/handover.py`, `bin/doctor.sh`, `bin/audit-to-funes.py`):
  - Tri-state `SM_FUNES_MEMORY` (`1` = force on, `0` = hard off, unset/empty = auto-enabled whenever the checkout's `origin` is explicitly trusted in `$FUNES_HOME/config.toml` `[repo_remotes]` and `.funes.toml` is not `UNTRUSTED`, `OVERRIDDEN`, or `INVALID`; invalid values exit `2` in CLI mode and never block `Stop` hooks).
  - `bin/auto-sync-memory.py` (`--hook <claude-session-start|claude-stop|agy>`, `--trigger <hold|close-out|handover> [--flush-now]`, `--worker`, `--status [--json]`, `--selfcheck`): `<20ms` pure-Python Layer-0 `os.lstat` trust + ambient-credential + local-diff precheck, `.cwd // .workspacePaths[0]` hook stdin routing, zero-FD `setsid` detachment, single-flight `$FUNES_HOME/auto-sync/locks/<repo-slug>.lock` (`O_NOFOLLOW`), two-tier `20s`/`120s` turn coalescing vs `0s` boundary flushes with monotonic `dirty_gen`/`synced_gen` trailing passes, `funes push --current-repo --if-ahead --probe-timeout-ms 2500` (`funes` v1.20.0+ with v1.17.0+ fallback), credential-`mtime`-aware backoff, secret-holdback quarantine suppression, and `<256 KiB` `0600` token-scrubbed logs.
  - `bin/init-repo-funes.sh --check` TOFU URI value verification (`OVERRIDDEN:<local_uri>` when `.funes.toml` diverges from `[repo_remotes]`), `--keep-live-cwd` live worktree trace harvesting in `bin/preserve-worktree-traces.py`, `git cat-file --batch` blob streaming in `bin/audit-to-funes.py`, `-event-hold-` step recognition in `bin/handover.py`, and `funes auto-sync` + Antigravity (`agy`) plugin staleness rows in `bin/doctor.sh`.

## 0.1.61

- Autonomous agentic intelligence & kernel safety upgrades (Wave 3):
  - `bin/route-lenses.py` + `bin/launch-checker.sh --auto-lenses [--auto-tier] [--write-lenses FILE]`: deterministic path, diff-hunk, and hotspot router emitting deduplicated specialist `--lens` lists (with non-evictable `redteam/*` priority) and recommended risk tiers (`light | normal | critical`).
  - `bin/repo-map.py` (+ bounded skeleton injection in `bin/plan-committee.sh`): pure-stdlib AST/signature codebase skeletonizer across Python, TypeScript/JS, Go, Rust, Bash, and Terraform with cross-file reference ranking, `--focus` neighborhood boost, hard `--max-tokens` (`ceil(bytes/3)`) budget, and optional `<git-common-dir>/secondmate-repomap/` tree-SHA cache.
  - `bin/contract-diff.py`: hardened git-blob structural comparator (`--base`, `--head`, `--fail-on-breaking`) classifying `BREAKING` vs `ADDITIVE` contract changes across OpenAPI/Swagger JSON, Python public schemas/callables/`argparse` flags, and TypeScript exported interfaces/types/functions.
  - `bin/diff-mutants.py`: isolated `0700` temp-copy diff-scoped micro-mutant verifier (`--repo`, `--base`, `--test-cmd`, `--max-mutants`, `--timeout`) providing machine `killed` vs `survived` negative-control proof without touching the target worktree.
  - `bin/browser-guard.js` + `bin/live-verify-guard.py`: static, CSP-safe, zero-`eval` browser preload script blocking mutating `fetch`/`XMLHttpRequest`/`sendBeacon`/form `POST`s and cross-host egress with `window.__smGuardLog` telemetry, LL(1) + sequential-quantifier ReDoS validation, and deterministic fault/latency mock rules.
  - 3 new specialist checker lenses: `bin/lenses/redteam/ci-workflows.md`, `bin/lenses/qa/concurrency-races.md`, and `bin/lenses/qa/migration-compat.md` (registered in `ROUTER.md` and `README.md`).
  - `bin/distill-lessons.py`, `bin/os-sandbox.sh` (+ opt-in `SM_OS_SANDBOX=1` companion check in `bin/doctor.sh`), and `bin/claim-ledger.py` enhancements (`--intents` advisory overlap warnings, sidecar `heartbeat`, and read-only `reap --stale-after`).

## 0.1.60

- Governed cross-teammate session handover (`bin/handover.py`, `/secondmate-handover`, `skills/secondmate-handover/SKILL.md`) across `claude`, `pi`, and `agy` over shared Funes memory (`funes` v1.17.0 and `pushed_by`-attributed v1.19.0+): `list`, `claim`, `verify`, `prepare-and-verify`, `activate`, `status`, `complete`, `release`, and `--selfcheck`.
- Live cross-laptop ownership coordination (`secondmate-handover` turns + single-line `0644` `audit/events/handover/<eid>--<slug>.json` records + local `claim-ledger.py`) with duplicate-claim refusal, explicit `--reassign --reason` override, post-push read-after-write race arbitration, exact compensating `rollback_event_id` pairs, and fail-closed remote reachability enforcement.
- Strictly read-only verification pack (`HANDOVER_VERIFICATION.md` + `unpushed-edits.md` under `<git-common-dir>/secondmate-handover/<slug>/`) supporting both Mode A plain sessions and Mode B multi-session Secondmate task clusters (exact stage detection, ephemeral `$TMPDIR` detached-worktree `--test-cmd` execution, `<untrusted-handover-data>` prompt-injection neutralization, high-risk instruction/hook path warnings, and `[FAILED/REJECTED]` tool-call filtering) gated by a mandatory SHA+bundle-bound `hold.py` human approval before `activate`.
- Companion hardening: `bin/preserve-worktree-traces.py` preserves `is_error: true` on failed `claude`, `pi`, and `agy` `tool_result` blocks; `bin/audit-to-funes.py` surfaces handover event metadata headers; `bin/doctor.sh --selfcheck` isolates ambient `SM_FUNES_MEMORY` / `SM_TEAM_MODE`.

## 0.1.59

- Wave 4 Adaptive Supervisor Control Plane & Eval-Bench: composable 8-preset supervisor control plane (`surgical`, `repro-first`, `spike`, `audit-only`, `standard`, `codemod`, `hotfix`, `critical`) backed by `bin/gate-kernel.py` outside-worktree `<git-common-dir>/secondmate-state/<task-id>/` (`0700`/`0600`, `O_NOFOLLOW`), post-diff risk escalation (`verify-diff` with Andon-style net hunk sink growth, mode `120000` symlinks, binary swaps, `intent-drift`, and Python AST `slop` signals), `verify-inherited` takeover reconciliation, `SM_AGENT_ROLE` child-session fences, and credential-scrubbed `verify-gate.sh --test` subshells.
- Unified model resolution & `Plan-of-3`: `bin/models.py resolve-slot` (`--kind planner|reason`) + fail-closed `check-fallback` (`R1: maker.family != checker.family`, `R2: critical -> frontier`); `bin/committee-output.py` exit `3` (`FATAL_PROVIDER_ERROR`) vs exit `4` (`TRANSIENT_THROTTLE`) with `<2s` fast-fail and `--mode full|plan-of-3` blind shuffled synthesis (`hybrid_grafts`) in `bin/plan-committee.sh`; `/dev/urandom` nonce-fenced `O_NOFOLLOW` stdin context streaming in `bin/reason.sh`.
- Multi-layer loop guards & forward-commit escape pivot: 5-layer deterministic `bin/worker-loop-guard.py` (including label-stripped `0.1`-rounded `A-B-A-B` stale-call detector and number-masked `tool_error_streak` `[Repeated failure]` steering) and `bin/loop-controller.py` (`reverify`-style pinned `ESTABLISHED`/`KNOWN FALSE` negative-memory ledger, root-file-safe `Makefile:10` 1-to-1 lineage, `A->B->A` `git patch-id --stable` / `tree_sha` oscillation tripwires, 1-shot de-anchored `+1`-tier `PERMIT_ROUND_4_CLEANUP`, Path E3a Non-Relaxing Andon Hold vs Path E3b forward clean-slate commit `git read-tree --empty && git read-tree <base-sha>`).
- Scoped re-review, per-side quote grounding & zero-diff artifact sink: `bin/launch-checker.sh --scoped-rereview --fix-base <sha>` and `--artifact <file>` (`bin/checker-research-prompt.md`) emitting `SM_DONE_REPORT:<id>` (exit `6` in `bin/dispatch-report.py` and `bin/spawn-sub-sup.sh`), plus `\x00`-sentinel per-side `QuoteGrounder`, fail-open empty-grounding refutation rejection, and incomplete cutoff guard in `bin/verdict.py`.
- 3-tier behavioral eval & benchmark harness (`bin/eval-bench.py` + `tests/eval_corpus/`): `--offline` (`<5s`, `$0` deterministic replay across 20 curated cases), `--live` (8 seeded defects + 4 benign controls, honest `PROVIDER_UNAVAILABLE` exit `3` when cut off), and `scorecard` (`$0` passive `asset_pin_sha256` + precision/escape telemetry).

## 0.1.58

- Supervisor power tools (Wave 2):
  - `bin/repo-signals.py`: deterministic stdlib git hotspot (`LOC + churn` percentile), historical co-change partner, and static caller radar reading strictly from git commit/tree objects (`-c core.fsmonitor=false -c core.hooksPath=/dev/null`), wired into `bin/build-supervisor-context.py` `overlaps()` from `--base-sha` history within hard token caps.
  - `bin/lens-curator.py` (+ optional `--confirmed-lens` / `--rejected-lens` flags on `bin/log-round.sh`): read-only checker-lens precision & coverage curator (`noisy-candidate | watch | keep`) with multi-lens anti-contamination attribution.
  - `bin/rule-table-sync.py`: zero-dependency stdlib `rule-table@1` verifier and SHA-256 sealer (`check`, `seal`, `impact`, `--selfcheck`) for `critical`-tier boundary/pricing/RBAC specs (`negative_controls`, `source_is_code_only`, and strict live-failing `known_violation` enforcement).

## 0.1.57

- Checker & supervisor verification hardening: explicit untrusted-input prompt-injection boundary in `bin/checker-prompt.md` and nonce-delimited diff/prior-verdict/`--raw-spec` framing in `bin/launch-checker.sh`; caller-reachability counterevidence gate (`refuted by guard at <file:line>`) with explicit `redteam/*` external-boundary and client-side UI carve-outs.
- Line-agnostic structural fingerprints (`SF-...`) alongside exact v1 `F-...` finding IDs in `bin/pr-review-state.py`, preserving maintainer waivers across rebases/line shifts without cross-bug or rewritten-security-sink collisions.
- Structured `AC-1..AC-N` ticket requirement coverage when `--raw-spec` / `--raw-spec-text` is supplied, plus optional additive `owner_decisions` envelope support across `bin/checker-envelope.md`, `bin/verdict.py`, `bin/review-attestation.py`, `bin/pr-review-state.py`, and `bin/hold.py`.
- Pure-stdlib BM25 ($k_1=1.5, b=0.75$, $3\times$ frontmatter tag boost, non-negative smoothed IDF) in `bin/lesson-lookup.py`, new `bin/lenses/architecture/{ROUTER,coupling,boundaries}.md` review role, 3 anti-brittle test checks in `bin/lenses/qa/test-reality.md`, root-cause fix grouping on `fail` rounds, and non-dirtying maker deferred observations (`.secondmate/deferred.md` -> `audit-log.py add --consume-deferred`).

## 0.1.56

- Opt-in team workflow: immutable shared events, clone-local generated views, evidence-backed lesson feedback/proposals, shared task ownership guidance, and declared scope. Legacy mode remains the default.
- GitHub MERGE-queue integration pins the reviewed task SHA, observes its merge, proves committed state before cleanup, preserves unknown/pending resources, and uses expected-head leases only for conditional deletion. Candidate application CI must be provisioned independently by the repository owner; the exact-task human hold does not separately approve the advancing combined candidate.
- Fail-closed approval/claim history, exact ownership and explicit cleanup backend; corrupt/unreadable/malformed evidence is UNKNOWN. Team SUCCESS event-write failures never fall through to legacy integration. Legacy hold delta-equivalence is ignored in team mode.
- Scope/gate, cleanup and queue regressions use isolated temporary Git repositories and fake remote services; these do not prove hosted enforcement or ten-worker runtime capacity.

## 0.1.55

- Model tiers: critical / normal / light resolved by `bin/models.py` from `~/.config/secondmate/models.json` (`SM_MODELS_CONFIG`); `launch-checker` takes `--tier`. R1: maker and checker must differ in family, no override. R2: critical needs a frontier checker; override only with `--allow-light-checker --reason`, which is logged. Owner's critical tier: GLM 5.3 maker via pi, Sonnet 5.5 checker.
- Ponytail escalation: loop rounds 1-2 run ponytail FULL, round 3 and later ULTRA (`bin/models.py ponytail-level`).
- Fix-only rule: the checker FAILs only on CONFIRMED defects with a concrete failing input; anything else is a note. At most 2 fix rounds.
- Hold delta-equivalence (opt-in, default OFF, `SM_HOLD_DELTA_EQUIVALENCE=1`): an approved hold may stand for a later tip that only adds clean base merges and ledger commits while the task's own files are unchanged; writes one `hold_reused` ledger line. Anything uncertain refuses.
- PR mode base: `merge-sequencer --via-pr` builds the merge on `origin/<base>`; local ledger-only commits are carried in; pure-append ledger conflicts resolved; other divergence refuses (`DIVERGED`, `MERGE_CONFLICT`, exit 3). Local history is never rewritten.
- Bypass fix: `launch-checker` refuses `pi --model/--provider` given after `--` (they would override the tier-resolved checker) unless `--allow-model-override --reason TEXT`, which is logged.
- Docs: `docs/TEAM-SETUP.md` (teammate install, own models.json with their account's inference-profile ARNs).

Earlier versions: see git history (0.1.54 and before).
