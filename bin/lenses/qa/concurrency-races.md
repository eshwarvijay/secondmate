# QA sub-lens: concurrency-races (state machines, locking & idempotency)

Your question: what breaks when two requests, workers, tabs, timers, or retries interleave on the same state?
Reconstruct the concrete two-actor interleaving (`Actor A step 1 → Actor B step 1 → Actor A step 2`) at
`file:line`. Any CONFIRMED reachable race, deadlock, lost update, or non-idempotent side effect = `fail`.

- **Check-then-act (TOCTOU).** Reading state (`exists()`, balance/quota check, open-claim fold, status check)
  outside the lock or transaction and mutating afterward. Require atomic compare-and-swap, `SELECT ... FOR UPDATE`,
  unique constraint handling, `O_CREAT | O_EXCL`, or re-checking inside the exclusive lock.
- **Lost updates & read-modify-write.** Two concurrent readers load version `v1`, modify disjoint or shared
  fields in memory, and write back without optimistic version checks (`ETag` / `version` column) or serialized
  locking — silently overwriting the peer's update.
- **Lock ordering & re-entrancy deadlocks.** Acquiring multiple locks (`lockA → lockB` in one path, `lockB → lockA`
  in another), holding a lock across blocking network/subprocess I/O without a bounded timeout, or failing to
  release locks/tempfiles on exception/signal paths.
- **Non-idempotent retries & webhook handlers.** At-least-once delivery (queue redelivery, webhook retry,
  client double-submit, crash recovery) charging twice, appending duplicate state transitions, or emitting
  duplicate external side effects because no idempotency key / terminal-state guard is enforced atomically.
- **Partial-failure dirty state.** Multi-step mutations across files, DB rows, git refs, or external APIs
  where step 2 fails after step 1 committed, leaving wedged or contradictory state with no rollback, atomic
  temp-file `os.replace`, or compensating recovery path.
- **Process / async lifecycle leaks.** Child processes, background threads, or tasks spawned without timeout +
  process-group termination (`killpg`) or `await`/join cleanup, leaving orphan writers racing subsequent runs.
