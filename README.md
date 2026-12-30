<p align="center">
  <img src="assets/secondmate.svg" alt="secondmate" width="240" />
</p>

<h1 align="center">secondmate</h1>

<p align="center">
  <em>Your agent writes the code. A rival model tries to break it.<br/>Only what survives ships, and only when you say go.</em> 🐾
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-0.1.63-4C8BF5?style=flat-square" alt="version 0.1.63" />
  <img src="https://img.shields.io/badge/Claude_Code_·_Agy_·_Pi-plugin-6E56CF?style=flat-square" alt="Claude Code · Agy · Pi" />
  <img src="https://img.shields.io/badge/bash_+_python-informational?style=flat-square" alt="bash + python" />
  <img src="https://img.shields.io/badge/license-MIT-3FB950?style=flat-square" alt="MIT" />
  <img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/eshwarvijay/secondmate/main/.github/badge-clones.json&style=flat-square" alt="clones" />
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/eshwarvijay/secondmate/main/.github/clones-chart.svg?v=26" alt="plugin downloads over time" width="600" />
</p>

---

An AI coding agent that writes *and* reviews its own code shares its own blind spots. The same
model that missed an edge case while writing will nod past it on review, write a test that
passes the bug, and declare victory.

**secondmate** fixes the loop structurally. You hand a goal to an **Adaptive Supervisor**; it
picks the right gear for the job (`surgical` fast-path, `spike` deep research, `Plan-of-3` blind
synthesis, or `6-model` critical committee), isolates the **Maker** in its own git worktree,
pits a **rival model family** against the diff as an edit-locked **Checker**, breaks out of
stuck loops automatically, syncs team memory in the background via **`funes`**, and parks at a
SHA-bound human hold before anything lands.

## Quick start

**Claude Code:**

```sh
claude plugin marketplace add eshwarvijay/secondmate
claude plugin install secondmate@secondmate
```

**Antigravity (`agy`):**

```sh
agy plugin install https://github.com/eshwarvijay/secondmate
```

Run `/secondmate-doctor` once — it detects and installs missing companions (`pi`, `herdr`,
`ponytail`, `adhd`, `funes`) with your approval — then hand any task to the loop:

```text
/loop-task add a rate limiter to the API and prove it works
/secondmate-reason why does this test flake only in CI?
/secondmate-handover
```

> **One-time model config:** Copy `bin/models.example.json` to `~/.config/secondmate/models.json`
> and fill in your account's inference-profile ARNs (see [docs/TEAM-SETUP.md](docs/TEAM-SETUP.md)).
> No external harness yet? secondmate falls back to a distinct model in-session so the maker is
> still never its own checker.
>
> **Best with [herdr](https://herdr.dev/).** Inside `herdr`, maker worktrees and checker panes run
> visibly side-by-side with live stall detection (`herdr worktree create`, `herdr agent`,
> `herdr pane run`). Anywhere else, secondmate runs headlessly with the exact same guards.

## How it works

Once a task is iterative, verifiable, and carries real risk, your top-level session stays
responsive and dispatches a fresh **sub-agent-supervisor** (solo, or up to 10 in a concurrent
batch) to drive the full loop inside an isolated context:

```mermaid
flowchart LR
    Goal(["/loop-task goal"]) --> Sup["Adaptive Supervisor"]
    Sup -->|"Surgical"| Maker["Isolated Maker<br/>(worktree + scope guard)"]
    Sup -->|"Plan-of-3 / 6-Model"| Plan["Blind Plan Synthesis"] --> Maker
    Sup -->|"Research / Audit"| Spike["Read-Only Explorer"] --> Check["Rival-Family Checker<br/>(edit-locked + lenses)"]
    Sup -->|"Session Handover"| Hand["Verify Pack + Hold"] --> Maker
    Maker --> Risk["Post-Diff Risk Floor"] --> Check
    Check -->|"confirmed defect"| Loop{"Round < 3?"}
    Loop -->|"fix"| Maker
    Loop -->|"Round-3 escape"| Pivot["Clean-Slate Pivot / Andon"] --> Maker
    Check -->|"pass"| Gate{"Verify Gate"}
    Gate -->|"pass"| Hold{{"Your Approval (SHA-bound)"}} --> Ship(["Ship + Sync Memory"])
```

| Route | Presets | What runs |
|---|---|---|
| **Surgical** | `surgical`, `hotfix` | Skips multi-model planning → isolated Maker → `gate-kernel.py` post-diff risk check → cross-family Checker → Verify Gate → Hold |
| **Research & Audit** | `spike`, `audit-only` | Zero-diff investigation verified by the Checker against `checker-research-prompt.md` → verified report (`SM_DONE_REPORT`) |
| **Implementation** | `standard`, `repro-first`, `codemod`, `critical` | Blind `Plan-of-3` synthesis (or full `6-model` committee + `/adhd` on critical work) with `repo-map.py` skeletons → Maker → specialist Checker lenses → Verify Gate → Hold |
| **Session Handover** | `/secondmate-handover` | Claims a teammate's session or task cluster via `funes`, builds a read-only verification pack (`HANDOVER_VERIFICATION.md` + `unpushed-edits.md`), pauses at a human hold, and resumes at the exact stage |

## What makes it different

- **Cross-family adversarial checking.**
  Maker and Checker must come from different model families (`R1` enforced by `models.py`, no
  override), and `critical` diffs require a frontier Checker (`R2`). Findings must cite a
  concrete failing input, pass per-side diff quote grounding, and clear caller-reachability
  counterevidence checks across 5 specialist lens roles (`redteam`, `qa`, `architecture`,
  `reverse-engineer`, `research`).

- **Fast by default, unbypassable after the diff.**
  Starting in `surgical` mode never weakens review: `gate-kernel.py verify-diff` inspects the
  actual committed diff outside the worktree (catching symlinks, binary swaps, auth/subprocess/CI
  sinks, hotspot churn, and AST slop) and auto-escalates Checker tier and mandatory lenses before
  untrusted tests ever run.

- **Stuck-loop immunity.**
  Five-layer `worker-loop-guard.py` stops spinning tool calls mid-flight. Across rounds,
  `loop-controller.py` maintains a pinned `ESTABLISHED` / `KNOWN FALSE` negative-memory ledger,
  catches `A → B → A` patch oscillation, and triggers a Round-3 clean-slate forward pivot (or
  non-relaxing Andon hold) instead of compounding broken fixes.

- **Zero-touch team memory & governed handover.**
  In repos with a trusted `.funes.toml`, detached `<20ms` `auto-sync-memory.py` hooks index and
  push transcripts and `audit/` records to GCS or Hugging Face behind TruffleHog secret scanning.
  Teammates hand off live work via `handover.py` with `active_owner` arbitration and
  verify-before-edit human gates.

- **Behavioral evals & hardened CI.**
  `eval-bench.py` replays a deterministic offline corpus in `<5s` for `$0` and runs live
  seeded-mutant vs. benign-control canaries. For pull requests, a SHA-pinned GitHub Actions
  workflow runs the supervised Checker outside the PR workspace under OS-user isolation.

## Commands

| Command | What it does |
|---|---|
| `/loop-task <goal>` | Run a change end-to-end through the adaptive maker/checker loop, verify-gate, and SHA-bound human hold |
| `/secondmate-reason <question>` | Ask a read-only, tool-free reasoning model (`reason.sh`) for root-cause analysis, plan review, or a pre-mortem |
| `/secondmate-handover [args]` | Discover, claim, verify behind a mandatory human hold, and resume cross-teammate sessions via `funes` |
| `/secondmate-verify <args>` | Run the standalone exact-SHA `verify-gate.sh` pre-integration check on a maker worktree |
| `/secondmate-doctor` | Auto-detect and install companions (`pi`, `herdr`, `ponytail`, `adhd`, `funes`, `trufflehog`) and heal config/skill drift |

## Documentation

| Guide | What's inside |
|---|---|
| [`docs/REFERENCE.md`](docs/REFERENCE.md) | Complete technical reference: `bin/*` CLI catalog, `SM_*` env vars, model tiers, context caps, specialist lenses, CI workflow & selfchecks |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Roles, stage-by-stage guarantees, security boundaries, state machines & solo/batch dispatch mechanics |
| [`docs/TEAM-SETUP.md`](docs/TEAM-SETUP.md) & [`docs/team-workflow.md`](docs/team-workflow.md) | One-time `models.json` setup, GitHub merge-queue team mode & shared `funes` memory |
| [`docs/external-dispatch.md`](docs/external-dispatch.md) | Headless external OS-process dispatcher contract (`claude -p`, `hold-watch.sh`, `progress-ledger.py`) |
| [`CHANGELOG.md`](CHANGELOG.md) | Release history |

## Requirements

`git`, `gh`, and `python3` (3.10+). External multi-model harnesses (`pi`, `herdr`, `ponytail`,
`adhd`, `funes`, `trufflehog`) are optional and installed on demand by `/secondmate-doctor` with
SHA-256 / SRI verification where applicable.

## License

[MIT](LICENSE) © Eshwar Vijay
