# Architecture lens — router

Structural coupling and module-boundary review, layered on the base checker (read-only + `{verdict}`
envelope already in force). Each sub-lens adds only its specialized hunt. Not generic logic bug-finding
(base lens) or auth/injection hunting (`redteam`).

**How the supervisor uses this:** match the diff to the rows and inject only what applies:

```
launch-checker.sh --lens architecture/coupling --lens architecture/boundaries -- -p "<review + diff>"
```

| Sub-lens | Hunts | Load when |
|---|---|---|
| [coupling](coupling.md) | hidden co-change links, volatile-import inversions, special-case proliferation | changes spanning modules, shared constants/schemas, or structural refactors |
| [boundaries](boundaries.md) | layer violations, cross-module internal reach-ins, circular dependencies | route/CLI handlers, DB/infra adapters, package exports, or `ARCHITECTURE.md` rules |
