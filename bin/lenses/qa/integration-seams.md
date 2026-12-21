# QA sub-lens: integration-seams (do the parts work together?)

Unit tests routinely stay 100% green while component hand-offs break. Your question: do both sides of every
boundary touched by this diff actually agree at runtime? A confirmed cross-boundary mismatch = `fail`.

- **Caller–callee & wire contracts.** Check both sides of every seam touched (API ↔ UI, producer ↔ consumer,
  CLI ↔ subprocess, serializer ↔ parser, config ↔ runtime). Verify field names, types, nullability, status
  codes, ordering, and error envelopes against the *real* caller/callee code — never trust one side's assumption.
- **Mocked-boundary divergence.** Wherever tests mock or stub a collaborator, open the real collaborator and
  compare its actual signature, return shape, raised exceptions, and side effects to the mock. A mock that
  returns a shape or behavior the real collaborator no longer produces is a CONFIRMED seam/test-reality defect.
- **State & context propagation.** Trace auth/tenant identity, request/trace IDs, cache keys, timeouts/deadlines,
  cancellation, feature flags, and headers across every hand-off. Flag values silently dropped, re-encoded,
  or defaulted differently after crossing a boundary.
- **Lifecycle, ordering & partial failure.** Check initialization order, callback/stream termination, retries and
  idempotency across components, cleanup/teardown hooks, and partial failures that leave sibling components out
  of sync.
- **Boundary proof.** For changes spanning multiple modules or crossing a process/HTTP/storage boundary, verify
  there is at least one test or live probe exercising the real seam (not only isolated unit tests with mocks).
  Name the exact seam and concrete input that breaks across it.
