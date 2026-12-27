# Changelog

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
