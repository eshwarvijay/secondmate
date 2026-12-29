# Architecture sub-lens: coupling (do things that change together live together?)

Your question: did this change introduce hidden co-change traps, inverted dependency direction, or brittle
point-patches? Respect the base `FAIL RULE`: fail (`CONFIRMED`) when a coupling defect causes a concrete
runtime/sync bug, circular import, or violates an explicit contract in `ARCHITECTURE.md`, `CLAUDE.md`, or
the task spec; record subjective refactor opportunities under `## NON-BLOCKING`.

- **Hidden links (silent co-change traps).** Flag duplicated switch/enum lists, magic keys, or mirrored
  validation logic across files where updating site A without site B silently breaks behavior — cite both
  `file:line` sites and construct the input that diverges.
- **Needless links & volatile-import inversion.** Flag stable core/domain modules importing volatile UI,
  CLI, transport, or vendor-specific leaf modules (`core -> cli/http`), or general helpers taking
  caller-specific boolean mode flags that entangle unrelated callers.
- **Special-case proliferation.** Flag point-patch `if (caller == "x")` branches, swallowed exceptions, or
  adhoc workarounds bolted onto shared paths instead of fixing the underlying contract invariant.
- **Surplus pass-through layers.** Note zero-value wrapper functions/classes or dead config knobs with no
  independent reason to vary (`## NON-BLOCKING` unless the task explicitly scopes dead-code/untangle cleanup).
