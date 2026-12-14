## 2026-12-11 — PR mode decisions

- Decided: merge commit only (squash would break exact-sha lineage), no --admin/--auto, no base push, no auto-update of PR branch, lock across CI wait, audit lines ride the task PR or the next one.
- Checker finding: origin host substring match; fixed to exact host parse before the lock, 22 refused forms tested.
- Escalated: hold 79f6a991 approved by the owner. Not verified: real GitHub/gh/branch protection/CI (fake gh only).
