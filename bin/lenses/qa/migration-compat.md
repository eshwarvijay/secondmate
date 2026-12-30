# QA sub-lens: migration-compat (rolling deploys, schemas & state evolution)

Your question: does this change stay safe while `vN` (old code/data) and `vN+1` (new code/data) coexist in
production, persisted files, caches, or CLI callers? Trace exact reader/writer skew at `file:line`. Any
CONFIRMED backward/forward incompatibility that breaks live upgrades, existing persisted state, or rollback = `fail`.

- **Expand-then-contract violations (DB / JSONL / cache / KV).** Renaming, dropping, tightening `NOT NULL`,
  or changing the type/units of a persisted column, JSON key, ledger event, or cache entry in the same deploy
  that stops writing or reading the old shape. During a rolling deploy or rollback, `vN` reads `vN+1` writes
  and `vN+1` reads historical `vN` records.
- **Wire & CLI contract breaks.** Removing or renaming HTTP endpoints, required request fields, response keys,
  enum variants, CLI flags, exit-code meanings, or environment variables without a compatibility alias or
  explicit version bump + caller migration.
- **Legacy state & missing-field defaults.** Assuming newly added fields exist on pre-existing records on
  disk or in storage (`record["new_field"]` `KeyError` / `TypeError` on older JSON/DB rows). Verify old
  records parse cleanly with safe defaults.
- **Irreversible or locking migrations.** Unbatched backfills, table-rewriting DDL on hot tables without lock
  timeouts, or destructive data transforms that destroy rollback viability if `vN+1` is reverted.
- **Feature-flag & config rollout safety.** Risky behavioral shifts shipping default-ON with no kill switch,
  or invalid/unknown flag values failing open instead of failing closed or falling back to safe legacy behavior.
