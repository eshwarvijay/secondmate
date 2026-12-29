# Changelog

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
