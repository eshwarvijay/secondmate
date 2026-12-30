# Red-team sub-lens: ci-workflows (GitHub Actions & CI/CD pipelines)

Hunt untrusted PR, issue, branch, comment, or artifact data reaching privileged CI execution, tokens, or
caches. Name the exact attacker-controlled trigger/input and trace source → sink at `file:line`. Any
CONFIRMED privilege escalation, secret exposure, or untrusted code execution = `fail`.

**High-severity CI sinks to trace:**
- **`pull_request_target` / `workflow_run` executing untrusted code** — checking out PR head (`ref: ${{ github.event.pull_request.head.sha }}` or `head.ref`) and running repo scripts, tests, linters, `npm ci`, `pip install`, build steps, or local composite actions with base-repo secrets or write `GITHUB_TOKEN`.
- **Expression script injection in `run:` blocks** — direct interpolation of `${{ github.event.issue.title }}`, `pull_request.title`, `pull_request.body`, `comment.body`, `review.body`, `head_ref`, `commits[*].message`, or `discussion.*` inside shell scripts instead of passing via step `env:` variables (`"$UNTRUSTED_VAR"`).
- **Mutable / unpinned third-party actions** — `uses: owner/action@main` or `@v1` instead of a full 40-char commit SHA (especially when secrets or write permissions are in scope).
- **Over-broad `GITHUB_TOKEN` permissions** — missing top-level `permissions: contents: read` least-privilege default, or granting `contents: write`, `packages: write`, `id-token: write`, or `pull-requests: write` to jobs that run untrusted inputs or tests.
- **Artifact & `GITHUB_ENV` / `GITHUB_PATH` poisoning** — downloading artifacts from an untrusted `workflow_run` / PR job and sourcing, executing, or extracting them without path-traversal protection, or letting untrusted output write multiline payloads into `$GITHUB_ENV`, `$GITHUB_OUTPUT`, or `$GITHUB_PATH`.
- **Cross-trust-boundary cache poisoning** — untrusted PR jobs writing dependency/build caches keyed such that `main` or release workflows restore and execute poisoned binaries or scripts.

**Build the concrete exploit path:**
- Expression injection: PR branch named `feat"; printenv | base64 #` interpolated via `${{ github.head_ref }}` in `run:`.
- `pull_request_target`: fork PR modifies `package.json` `postinstall` or `Makefile` executed after `actions/checkout` of `head.sha`.
