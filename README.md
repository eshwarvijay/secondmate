<p align="center">
  <img src="assets/secondmate.svg" alt="secondmate" width="144" />
</p>

<h1 align="center">secondmate</h1>

<p align="center">
  <em>One model writes the change. A rival model tries to break it.<br/>Nothing lands without your word.</em>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/release-0.1.64-111111?style=flat-square" alt="release 0.1.64" />
  <img src="https://img.shields.io/badge/works_with-Claude_Code_·_Agy_·_Pi-111111?style=flat-square" alt="Claude Code · Agy · Pi" />
  <img src="https://img.shields.io/badge/license-MIT-111111?style=flat-square" alt="MIT license" />
  <img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/eshwarvijay/secondmate/main/.github/badge-clones.json&style=flat-square&color=111111" alt="clones" />
</p>

---

An AI coding agent that writes *and* reviews its own code shares its own blind spots: it nods past the edge case it missed, writes a test that passes the bug, and calls the job done.

**secondmate** puts an adaptive supervisor between the idea and the merge — isolating the maker in a clean git worktree, pitting a rival model family against the diff, syncing team memory in the background, and parking on the exact commit until you say go.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/loop-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/loop-light.svg" />
    <img src="assets/loop-light.svg" width="880" alt="secondmate loop: Supervisor picks the gear, Isolated Maker builds and commits, Rival Checker tries to break the diff (looping or pivoting at round 3), Verify Gate checks the tree and tests, and Your Word approves the ship." />
  </picture>
</p>

## Start

<details open>
<summary><strong>Claude Code</strong></summary>

```sh
claude plugin marketplace add eshwarvijay/secondmate
claude plugin install secondmate@secondmate
```

</details>

<details>
<summary><strong>Antigravity (<code>agy</code>)</strong></summary>

```sh
agy plugin install https://github.com/eshwarvijay/secondmate
```

</details>

Run `/secondmate-doctor` once to check companions (`pi`, [`herdr`](https://herdr.dev/), `ponytail`, `adhd`, `funes`) and model setup ([team guide](docs/TEAM-SETUP.md)).

### Three commands to start with

- **`/loop-task <goal>` — ship a verified change.** Scales planning to the task, builds in an isolated worktree, runs a rival-model review and verification gate, and holds for your approval before merging.
- **`/secondmate-reason <question>` — think before touching code.** Sends a root-cause investigation, design trade-off, or pre-mortem to a dedicated read-only reasoning model.
- **`/secondmate-handover` — pick up where a teammate left off.** Pulls their live session or task from shared `funes` memory, verifies the inherited state read-only, and resumes after your sign-off.

## What a catch looks like

A maker adds seat-tier discounts and writes passing unit tests. Before you ever see a merge prompt, a rival model reviews the diff:

```text
Round 1 · rival checker (redteam/access-control, qa/test-reality) — FAIL

[CONFIRMED] src/billing/seats.py:42 — negative seat count credits the invoice.
  The new test only exercised seats=2 and seats=10.
  Passing seats=-3 returns total_cents=-3000 without raising.

→ Routed back to isolated maker · guard + regression test committed · Round 2 PASS
→ Verify gate clean at 9f4c21e

[hold 5cb46f69] Approve merge of sm/seat-discounts (9f4c21e)?
```

## How it adapts

You describe the task in plain English; the supervisor chooses the depth and upgrades automatically if the diff turns out riskier than it looked.

- **Small tweaks stay fast.** A button color or copy change skips multi-model planning, runs a quick rival check, and auto-escalates if the diff touches auth, security sinks, or hotspots.
- **Spikes and audits stay read-only.** Research and security investigations cross-check claims and citations without touching your working tree.
- **Hard changes get blind planning.** Multi-file features and critical paths synthesize three to six independent plans before a line of code is written, then run specialist security, architecture, contract, and mutation checks.
- **Stuck loops pivot cleanly.** Instead of stacking patch on broken patch, round-three oscillation resets from a clean forward commit with a ledger of refuted approaches — while background `funes` hooks keep team memory synced automatically.

## Documentation

[Technical Reference](docs/REFERENCE.md) &middot; [Architecture](docs/ARCHITECTURE.md) &middot; [Team Setup](docs/TEAM-SETUP.md) &middot; [Team Workflow](docs/team-workflow.md) &middot; [External Dispatch](docs/external-dispatch.md) &middot; [Changelog](CHANGELOG.md)

<details>
<summary>Clone activity</summary>
<br/>
<p align="center">
  <img src="https://raw.githubusercontent.com/eshwarvijay/secondmate/main/.github/clones-chart.svg?v=26" alt="plugin downloads over time" width="560" />
</p>
</details>

## License

[MIT](LICENSE) © Eshwar Vijay
