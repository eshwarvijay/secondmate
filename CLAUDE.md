# secondmate — project instructions

## Audit trail (bounded baseline, full history on demand)

@audit/INDEX.md

The legacy index above is generated and bounded; never hand-edit it. Legacy mode
continues updating it. Team mode freezes that tracked baseline and generates a local
ignored `.secondmate/` view instead; do not auto-import that generated team view.
The frozen baseline is not current team approval/ownership evidence. Use
`bin/audit-log.py list|search|show` on demand for task history, never load it in bulk.
Per-task history under `audit/flow/` and `audit/decision/` remains durable; team
aggregate events live under `audit/events/`. See `docs/team-workflow.md` for migration
and shared task ownership.

## Docs must stay in sync with code

Before every `git push`, update `README.md` and `docs/ARCHITECTURE.md` to reflect any changes to:
- `bin/` scripts (new scripts, changed flags, changed defaults)
- `skills/secondmate/SKILL.md` (new phases, changed patterns, updated commands)
- `.claude-plugin/plugin.json` (version bumps)
- Herdr integration patterns (pane/agent/worktree usage)

Specifically keep current:
- Version badge in README
- "What's inside" component table (add/remove/update rows for bin/ changes)
- "How it works" mermaid diagram (if the flow changes)
- Config vars table (`SM_*` env vars)
- Manual install selfcheck command (add new `--selfcheck` calls)
- ARCHITECTURE roles table, flowchart, stage-by-stage descriptions, component map

**Never push without checking these.** If a bin script changed, the README table must reflect it. If the skill changed, the ARCHITECTURE stages must reflect it.

Before relying on memory for this check, run the `drift-report` skill (`skills/drift-report/SKILL.md`) — it checks these same docs against the real `bin/` scripts for you.
