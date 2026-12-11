## 2026-12-11 — ledger locking and merge-sequencer ledger-only dirt (increment 1)

- Increment 1 of the parallel-supervisor ledger fix (owner request 2026-12-11). Dispatched solo sub-supervisor, claim ledger-concurrency.
- Plan committee ran 6+ planners (3 timed out and retried; adhd Claude sub-agent step not run). Design chosen: shared bin/ledger-lock.py (flock on <ledger>.lock, one os.write per line), merge-sequencer commits ledger-only dirt under the writers' locks before the gate, tolerates new ledger-only dirt during the gate, commits nothing after push, SM_STRICT_CLEAN=1 restores strict.
- Maker: pi Sonnet 5.5 (profile ARN, thinking high) under ponytail. Checker: gpt-5.6-terra via profile ARN, edit-locked. Lenses qa/coverage, redteam/injection, redteam/access-control.
- Rounds: 3 (r1 fail merge ledger excluded so tamper passed; r2 fail subdirectory --repo hid unrelated dirt; r3 pass). Ultra rule not triggered. verify-gate PASS at 79baa419 (all selfchecks + pytest 439 passed, 4 skipped).
- Hold b50fd28d answered approve. Merged by the dispatcher as 436750b (my own sequencer call was denied by the permission classifier). Increment 2 (task ledger-concurrency-pr, PR mode) ran in parallel, stacked, merged as 74e0b1c; see its own entry.
