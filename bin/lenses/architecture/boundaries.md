# Architecture sub-lens: boundaries (are module and layer contracts respected?)

Your question: does the change respect declared layer directions, public module surfaces, and ownership
seams? Fail (`CONFIRMED`) on circular imports, broken runtime isolation, or violations of documented
repository boundary rules (`ARCHITECTURE.md`, `CLAUDE.md`, linter contracts, `--raw-spec`); list advisory
layering cleanup under `## NON-BLOCKING`.

- **Layer-skipping shortcuts.** Check whether UI, HTTP route handlers, or CLI entrypoints bypass domain/service
  validation to mutate persistence, queues, or external clients directly (`route -> raw SQL/storage`),
  skipping invariants enforced on the canonical path.
- **Internal reach-ins.** Flag callers importing private `_internal` helpers, mutating another module's
  in-memory globals/caches, or coupling to undocumented file layouts instead of the module's public API.
- **Circular & upward dependencies.** Trace newly added `import` / `require` edges for direct or transitive
  import cycles (including lazy/TYPE_CHECKING masks hiding broken ownership) and upward edges from shared
  libraries into application entrypoints.
- **One canonical path per cross-cutting concern.** When the repository already standardizes auth, locking,
  subprocess execution, HTTP retries, or time/ID generation, flag ad-hoc reimplementations that bypass the
  shared primitive's safety guarantees at `file:line`.
