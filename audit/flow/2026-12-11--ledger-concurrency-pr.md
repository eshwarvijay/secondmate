## 2026-12-11 — merge-sequencer PR mode (increment 2)

- Increment 2 (owner request 2026-12-11: go through PRs instead of pushing to main). Task ledger-concurrency-pr, branch stacked on increment 1; own plan committee (7 planner outputs), own maker, own checker rounds, own hold 79f6a991.
- Design: opt-in --via-pr, PR head built in a throwaway worktree, new sm-pr/<task> branch, bounded check wait, merge commit pinned with --match-head-commit, lock held across the CI wait, exit codes 9-12, hold.py check-merge, audit-followup opt-in.
- Maker pi Sonnet 5.5 ponytail; checker gpt-5.6-terra; lenses qa/coverage, redteam/injection, redteam/access-control, redteam/secrets-supply-chain. Rounds: 2 (r1 fail origin host check accepted evilgithub.com; r2 pass). Gate PASS at d2568d12; pytest 439 passed, 4 skipped. Merged by the dispatcher as 74e0b1c, plugin.json 0.1.54.
