## 2026-12-11 — ledger locking and ledger-only dirt decisions

- Decided: lock convention <ledger>.lock kept; classify-and-commit allow-list is exact-path; tolerated files must be pure appends of valid JSON; mixed dirt refuses and commits nothing; lock files tolerated but never committed.
- Checker findings: r1 merge ledger excluded from classification (tamper carried through merge); r2 git status scoped to subdirectory hid unrelated dirt. Both fixed by the maker with new selfchecks.
- Escalated: nothing; hold b50fd28d approved by the owner at the exact sha. Merge step denied to the sub-supervisor by the classifier and performed by the dispatcher.
- Not verified: consumer repo (RFP-Agent), Linux/NFS, live multi-supervisor run.
