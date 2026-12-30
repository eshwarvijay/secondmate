"use client";

import { useEffect, useState } from "react";

interface StudioStep {
  id: string;
  num: string;
  title: string;
  script: string;
  status: "active" | "fail" | "pass" | "hold";
  statusLabel: string;
  command: string;
  outputLines: string[];
  note: string;
}

interface StudioScenario {
  id: string;
  tabLabel: string;
  summary: string;
  laneBadge: string;
  steps: StudioStep[];
}

const SCENARIOS: readonly StudioScenario[] = [
  {
    id: "rival-catch",
    tabLabel: "01 · Rival Catch",
    summary:
      "Maker ships passing happy-path unit tests; an edit-locked cross-family checker catches an invoice-credit exploit before you ever see a merge prompt.",
    laneBadge: "preset: standard · R1: zai ≠ qwen",
    steps: [
      {
        id: "rc-1",
        num: "01",
        title: "Isolate Maker",
        script: "mark-maker.sh · scope-guard.py",
        status: "active",
        statusLabel: "ISOLATED",
        command: "bin/new-worktree.sh --branch sm/seat-discounts && bin/mark-maker.sh",
        outputLines: [
          "[worktree] /repo/.secondmate-worktrees/sm-seat-discounts (branch sm/seat-discounts)",
          "[scope-guard] marker sealed outside worktree; primary checkout write-locked",
          "[maker: glm-5.3] implemented src/billing/seats.py + tests/test_seats.py",
          "[pytest] 2 passed in 0.14s (test_two_seats, test_ten_seat_tier)",
        ],
        note: "Maker works inside a dedicated linked git worktree; scope-guard.py blocks writes anywhere outside it.",
      },
      {
        id: "rc-2",
        num: "02",
        title: "Round 1 · Rival FAIL",
        script: "launch-checker.sh · verdict.py",
        status: "fail",
        statusLabel: "FAIL",
        command:
          "bin/launch-checker.sh --tier normal --lens redteam/access-control,qa/test-reality --diff-base origin/main",
        outputLines: [
          "[models.py] maker=glm-5.3 (zai) != checker=qwen3-coder-next (qwen) [R1 OK]",
          "[checker] --exclude-tools edit,write (hardcoded edit-lock)",
          '[CONFIRMED] src/billing/seats.py:42 — calculate_total(seats=-3, unit_cents=1000)',
          "  returns total_cents=-3000 (negative invoice credit); tests only cover seats>=2.",
          '{ "verdict": "fail", "confirmed_count": 1, "lenses": ["redteam/access-control", "qa/test-reality"] }',
        ],
        note: "Rival family reviews cold with edit/write tools stripped and fails only on confirmed defects with concrete inputs.",
      },
      {
        id: "rc-3",
        num: "03",
        title: "Round 2 · Scoped Fix & Gate",
        script: "verify-gate.sh",
        status: "pass",
        statusLabel: "PASS",
        command:
          "bin/launch-checker.sh --scoped-rereview --fix-base 4a19b0c && bin/verify-gate.sh --checked-sha 9f4c21e --freeze-task seat-discounts --test 'pytest -q'",
        outputLines: [
          "[maker: glm-5.3] committed ValueError('seats must be >= 1') + test_rejects_negative_seats (9f4c21e)",
          '[scoped-rereview] { "verdict": "pass", "confirmed_count": 0 }',
          "[verify-gate] clean tree=ok · HEAD==9f4c21e · env scrubbed (GH_TOKEN, AWS_*, *_API_KEY stripped)",
          "[verify-gate] pytest -q -> 3 passed in 0.16s · task frozen at 9f4c21e",
        ],
        note: "verify-gate.sh re-runs tests in a credential-scrubbed subshell and freezes the worktree at exact SHA 9f4c21e.",
      },
      {
        id: "rc-4",
        num: "04",
        title: "SHA-Bound Human Hold",
        script: "hold.py · merge-sequencer.sh",
        status: "hold",
        statusLabel: "HOLD",
        command:
          "bin/hold.py hold --task seat-discounts --action merge --sha 9f4c21e",
        outputLines: [
          "HOLD 5cb46f69 · task=seat-discounts · action=merge · sha=9f4c21e · token=8f2a91c4",
          "  R1: glm-5.3 (zai) -> qwen3-coder-next (qwen) · rounds=2 · tests=3 passed",
          "  Status: PARKED — awaiting explicit human token approval for commit 9f4c21e.",
        ],
        note: "Approve commit 9f4c21e below to simulate hold.py answer + merge-sequencer.sh teardown.",
      },
    ],
  },
  {
    id: "adaptive-lanes",
    tabLabel: "02 · Adaptive 4-Lane",
    summary:
      "Wave-4 composable control plane scales ceremony to risk and automatically escalates post-diff when a 'small tweak' touches auth or subprocess sinks.",
    laneBadge: "8 presets · gate-kernel.py floor",
    steps: [
      {
        id: "al-1",
        num: "01",
        title: "Surgical Fast Lane",
        script: "gate-kernel.py verify-diff",
        status: "active",
        statusLabel: "ESCALATED",
        command:
          "bin/gate-kernel.py verify-diff --task auth-header --repo . --base origin/main",
        outputLines: [
          "[triage] initial preset=surgical (planning=none, checker_tier=light)",
          "[gate-kernel] hunk touches src/auth/session.py + subprocess sink (+14 net sink lines)",
          "[gate-kernel] AUTO-ESCALATED floor -> tier=critical + mandatory redteam/access-control,redteam/injection",
          "[state] sealed outside worktree in <git-common-dir>/secondmate-state/auth-header/ (0700)",
        ],
        note: "Even if triage starts light, gate-kernel.py inspects the real git diff and enforces an unbypassable post-diff floor.",
      },
      {
        id: "al-2",
        num: "02",
        title: "Spike / Audit Zero-Diff",
        script: "launch-checker.sh --artifact",
        status: "pass",
        statusLabel: "REPORT",
        command:
          "bin/launch-checker.sh --artifact .secondmate/audit-findings.md --lens research/groundedness,research/assumption-audit",
        outputLines: [
          "[preset: audit-only] zero-diff research lane · no branch merge permitted",
          "[checker-research-prompt] verifying every file:line citation against HEAD git blobs",
          '[verdict] { "verdict": "pass", "grounded_citations": 18, "unverified_claims": 0 }',
          "SM_DONE_REPORT:audit-findings (dispatch-report.py exit 6)",
        ],
        note: "Read-only investigations still undergo rival citation verification without creating throwaway merge commits.",
      },
      {
        id: "al-3",
        num: "03",
        title: "Standard · Plan-of-3",
        script: "plan-committee.sh · repo-map.py",
        status: "pass",
        statusLabel: "SYNTHESIZED",
        command:
          "bin/plan-committee.sh --mode plan-of-3 --repo-map --task billing-proration",
        outputLines: [
          "[repo-map.py] AST skeletonized 84 files -> 2,410 tokens (cached by HEAD tree SHA)",
          "[plan-of-3] 3 orthogonal planners shuffled blind as Candidate 1..3",
          "[judge] synthesized Candidate 2 + hybrid_grafts from Candidate 1 (idempotency key guard)",
          "[committee-output.py] schema valid · <2s fast-fail active for fatal provider cutoffs",
        ],
        note: "Tool-free planners receive a deterministic AST signature map and are judged blind without model-brand bias.",
      },
      {
        id: "al-4",
        num: "04",
        title: "Critical Frontier + Mutants",
        script: "diff-mutants.py · rule-table-sync.py",
        status: "pass",
        statusLabel: "FRONTIER",
        command:
          "bin/diff-mutants.py --repo . --base origin/main --test-cmd 'pytest -q' --max-mutants 6",
        outputLines: [
          "[models.py] tier=critical -> R1 cross-family + R2 frontier checker enforced",
          "[rule-table-sync.py] check audit/rules/pricing.table.json -> rows_sha256 verified, negative_controls=ok",
          "[diff-mutants.py] isolated 0700 temp copy: 6/6 diff-scoped micro-mutants KILLED by test suite",
          "[verdict] PASS — tests proven sensitive to boundary mutations.",
        ],
        note: "Critical diffs pair frontier cross-family review with isolated mutation testing so vacuous tests cannot slip past.",
      },
    ],
  },
  {
    id: "round3-pivot",
    tabLabel: "03 · Round-3 Pivot",
    summary:
      "When a maker oscillates A → B → A across fix rounds, Secondmate halts the loop, resets forward to base, and hands a fresh +1-tier maker the pinned negative-memory ledger.",
    laneBadge: "worker-loop-guard.py · loop-controller.py",
    steps: [
      {
        id: "rp-1",
        num: "01",
        title: "Detect Patch-ID Oscillation",
        script: "loop-controller.py",
        status: "fail",
        statusLabel: "TRIPWIRE",
        command:
          "git diff origin/main..HEAD | git patch-id --stable | bin/loop-controller.py check-round --round 3",
        outputLines: [
          "[worker-loop-guard] strike 3 on repeated fix hunk in src/sync/cursor.py",
          "[loop-controller] TRIPWIRE: patch_id 7c31e9a matches Round 1 (A -> B -> A oscillation)",
          "[loop-controller] halting anchored maker; routing diagnose-escape -> Path E3b (clean-slate pivot)",
        ],
        note: "Deterministic git patch-id and tree_sha checks catch circular A->B->A regressions immediately at Round 3.",
      },
      {
        id: "rp-2",
        num: "02",
        title: "Forward Clean-Slate Reset",
        script: "loop-controller.py prepare-pivot",
        status: "active",
        statusLabel: "PIVOT",
        command:
          "bin/loop-controller.py prepare-pivot --worktree . --base-sha 2d90f11",
        outputLines: [
          "[prepare-pivot] preserving failed trajectory on refs/secondmate/pivots/cursor-r3 (never git reset --hard)",
          "[prepare-pivot] git read-tree --empty && git read-tree 2d90f11",
          "[prepare-pivot] committed forward clean-slate tree matching base 2d90f11 (audit history intact)",
        ],
        note: "History is never rewritten or force-pushed; a forward clean-slate commit restores exact base tree state.",
      },
      {
        id: "rp-3",
        num: "03",
        title: "Inject Anti-Memo Ledger",
        script: "loop-controller.py render-ledger",
        status: "active",
        statusLabel: "DE-ANCHORED",
        command:
          "bin/models.py ponytail-level --round 3 && bin/loop-controller.py render-ledger --task cursor-sync",
        outputLines: [
          "[ponytail] round 3 escalation -> level=ultra (minimal surface area)",
          "[ESTABLISHED] cursor token pagination resets sort order when updated_at ties occur",
          "[KNOWN FALSE] hypothesis 'increase batch limit to 500' — refuted at Round 2 (still drops tie rows)",
          "[spawn] fresh +1-tier maker launched with Anti-Memo ledger (zero sunk-cost transcript)",
        ],
        note: "Only tool-proven facts and refuted hypotheses cross the pivot boundary—never the stuck maker's prose.",
      },
      {
        id: "rp-4",
        num: "04",
        title: "Post-Pivot Round 1 PASS",
        script: "launch-checker.sh · verify-gate.sh",
        status: "pass",
        statusLabel: "PASS",
        command:
          "bin/launch-checker.sh --tier critical --lens qa/concurrency-races,qa/test-reality",
        outputLines: [
          "[maker +1] implemented composite (updated_at, id) keyset cursor in 19 lines",
          '[checker] { "verdict": "pass", "confirmed_count": 0, "notes": 0 }',
          "[verify-gate] HEAD==e81b44a · tie-cursor regression suite passed (0.19s)",
        ],
        note: "De-anchored from the dead-end patch, the upgraded maker solves the root cause cleanly in one round.",
      },
    ],
  },
  {
    id: "funes-handover",
    tabLabel: "04 · Funes Handover",
    summary:
      "Cross-teammate, cross-harness session takeover (`Claude Code` → `Antigravity` / `Pi`) over shared Funes memory, fenced by read-only verification and a mandatory human hold.",
    laneBadge: "auto-sync-memory.py · handover.py",
    steps: [
      {
        id: "fh-1",
        num: "01",
        title: "Zero-Touch Background Push",
        script: "auto-sync-memory.py",
        status: "pass",
        statusLabel: "SYNCED",
        command: "bin/auto-sync-memory.py --status --json",
        outputLines: [
          "[auto-sync] Layer-0 lstat TOFU check=ok (11ms) · origin matches trusted [repo_remotes]",
          "[auto-sync] harvested live worktree traces (preserve-worktree-traces.py --keep-live-cwd)",
          "[funes] pushed_by=alice · harness=claude · task=oauth-pkce · dirty_gen==synced_gen (gen 14)",
        ],
        note: "Detached background worker coalesces turns and scans with trufflehog before pushing to gs:// or hf://.",
      },
      {
        id: "fh-2",
        num: "02",
        title: "Claim & Race Arbitration",
        script: "handover.py claim",
        status: "active",
        statusLabel: "CLAIMED",
        command: "bin/handover.py prepare-and-verify --task oauth-pkce --test-cmd 'pytest -q'",
        outputLines: [
          "[handover] discovered Mode B Secondmate cluster: oauth-pkce (pushed_by=alice, stage=round-2-fix)",
          "[handover] wrote audit/events/handover/0193a8--oauth-pkce.json (active_owner=bob, harness=agy)",
          "[arbitration] post-push read-after-write verified sole active_owner=bob (no concurrent claim)",
        ],
        note: "Live active_owner claims with post-push read-after-write arbitration prevent duplicate concurrent takeovers.",
      },
      {
        id: "fh-3",
        num: "03",
        title: "Read-Only Bundle & Hold",
        script: "hold.py · HANDOVER_VERIFICATION.md",
        status: "hold",
        statusLabel: "HOLD",
        command:
          "bin/hold.py hold --task oauth-pkce --action approve-handover --sha handover:c4019ab:7f8e21",
        outputLines: [
          "[verify] ran pytest -q inside ephemeral detached $TMPDIR worktree (primary checkout untouched)",
          "[bundle] wrote HANDOVER_VERIFICATION.md + unpushed-edits.md (<untrusted-handover-data> fenced)",
          "[filter] 2 prior failed tool_result blocks tagged [FAILED/REJECTED] so errors aren't replayed",
          "HOLD 91d04e2a · action=approve-handover · bound to handover:c4019ab:7f8e21",
        ],
        note: "Inherited transcripts are untrusted data until verified in an ephemeral temp checkout and approved by a human.",
      },
      {
        id: "fh-4",
        num: "04",
        title: "Activate Isolated Worktree",
        script: "handover.py activate",
        status: "pass",
        statusLabel: "ACTIVE",
        command:
          "bin/handover.py activate --task oauth-pkce --hold-id 91d04e2a",
        outputLines: [
          "[gate-kernel] verify-inherited reconciled commit c4019ab against round-2 checker envelope",
          "[activate] materialized isolated maker worktree /repo/.secondmate-worktrees/sm-oauth-pkce",
          "[resume] Bob's Antigravity supervisor resumed exact Secondmate stage: Round 2 checker re-review",
        ],
        note: "Only after hold approval does handover.py materialize a marked maker worktree at the exact inherited stage.",
      },
    ],
  },
];

const SCENARIO_INSETS: readonly string[] = [
  "inset(0 75% 0 0 round 5px)",
  "inset(0 50% 0 25% round 5px)",
  "inset(0 25% 0 50% round 5px)",
  "inset(0 0% 0 75% round 5px)",
];

export function SupervisorStudio() {
  const [scenarioIdx, setScenarioIdx] = useState(0);
  const [stepIdx, setStepIdx] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [holdMerged, setHoldMerged] = useState(false);

  const scenario = SCENARIOS[scenarioIdx];
  const step = scenario.steps[stepIdx] ?? scenario.steps[0];

  useEffect(() => {
    if (!playing) return;
    const id = setInterval(() => {
      setStepIdx((prev) => (prev + 1) % SCENARIOS[scenarioIdx].steps.length);
    }, 3200);
    return () => clearInterval(id);
  }, [playing, scenarioIdx]);

  const selectScenario = (idx: number) => {
    const clamped = ((idx % SCENARIOS.length) + SCENARIOS.length) % SCENARIOS.length;
    setScenarioIdx(clamped);
    setStepIdx(0);
    setPlaying(false);
  };

  const handleApproveMerge = () => {
    setPlaying(false);
    setScenarioIdx(0);
    setStepIdx(3);
    setHoldMerged(true);
  };

  const handleResetHold = () => {
    setPlaying(false);
    setHoldMerged(false);
  };

  const isScenarioOne = scenarioIdx === 0;
  const showMergedTranscript = isScenarioOne && stepIdx === 3 && holdMerged;

  return (
    <div className="studio-wrapper">
      <div
        className="studio-window"
        data-testid="supervisor-studio-window"
      >
        {/* Top Window Chrome + Scenario Tabs */}
        <div className="studio-chrome">
          <div className="studio-titlebar">
            <div className="studio-dots" aria-hidden="true">
              <span />
              <span />
              <span />
            </div>
            <span className="studio-window-label tabular">
              {`secondmate · supervisor-studio · ${scenario.laneBadge}`}
            </span>
            <button
              type="button"
              className="studio-play-btn"
              onClick={() => setPlaying((p) => !p)}
              aria-pressed={playing}
            >
              {playing ? "Pause ❚❚" : "Auto-step ▶"}
            </button>
          </div>

          <div className="clip-tabs-shell clip-tabs-4 studio-scenario-tabs">
            <div
              className="clip-tabs-base"
              role="tablist"
              aria-label="Supervisor Studio scenarios"
            >
              {SCENARIOS.map((sc, i) => (
                <button
                  key={sc.id}
                  type="button"
                  role="tab"
                  aria-selected={scenarioIdx === i}
                  className="clip-tab-btn studio-tab-btn"
                  data-testid={`studio-scenario-${i + 1}`}
                  onClick={() => selectScenario(i)}
                >
                  {sc.tabLabel}
                </button>
              ))}
            </div>
            <div
              className="clip-tabs-overlay studio-tabs-overlay"
              aria-hidden="true"
              style={{ clipPath: SCENARIO_INSETS[scenarioIdx] }}
            >
              {SCENARIOS.map((sc) => (
                <span key={sc.id} className="clip-tab-active-pill studio-tab-btn">
                  {sc.tabLabel}
                </span>
              ))}
            </div>
          </div>
        </div>

        {/* Scenario Summary Strip */}
        <div className="studio-summary-bar">
          <p className="studio-summary-text">{scenario.summary}</p>
        </div>

        {/* Main Split Body: Step Timeline Rail + Terminal Output */}
        <div className="studio-body">
          <div className="studio-rail" role="listbox" aria-label="Scenario execution steps">
            {scenario.steps.map((s, idx) => {
              const isMergedStep = isScenarioOne && idx === 3 && holdMerged;
              const badgeStatus = isMergedStep ? "pass" : s.status;
              const badgeText = isMergedStep ? "MERGED" : s.statusLabel;

              return (
                <button
                  key={s.id}
                  type="button"
                  role="option"
                  aria-selected={stepIdx === idx}
                  data-active={stepIdx === idx ? "true" : "false"}
                  data-testid={`studio-step-${idx + 1}`}
                  className="studio-step-btn"
                  onClick={() => {
                    setPlaying(false);
                    setStepIdx(idx);
                  }}
                >
                  <div className="studio-step-top">
                    <span className="studio-step-num tabular">{s.num}</span>
                    <span className={`studio-pill studio-pill-${badgeStatus}`}>
                      {badgeText}
                    </span>
                  </div>
                  <span className="studio-step-title">{s.title}</span>
                  <span className="studio-step-script">{s.script}</span>
                </button>
              );
            })}
          </div>

          <div className="studio-terminal-pane">
            <div className="studio-terminal-scroll">
              <div className="studio-cmd-row">
                <span className="studio-prompt" aria-hidden="true">
                  $
                </span>
                <code>
                  {showMergedTranscript
                    ? "bin/hold.py answer --id 5cb46f69 --decision approve --token 8f2a91c4 && bin/merge-sequencer.sh --direct --checked-sha 9f4c21e"
                    : step.command}
                </code>
              </div>

              <div
                key={showMergedTranscript ? `${step.id}-merged` : step.id}
                className="studio-output"
                data-testid="studio-terminal-output"
              >
                {showMergedTranscript ? (
                  <>
                    <div className="studio-log-line">
                      [hold.py] decision recorded in decisions.jsonl (id=5cb46f69, sha=9f4c21e, approved)
                    </div>
                    <div className="studio-log-line">
                      [merge-sequencer] lock acquired · re-ran verify-gate.sh inside lock (HEAD==9f4c21e)
                    </div>
                    <div className="studio-log-line">
                      [review-attestation.py] sealed audit/reviews/BILL-42--seat-discounts.json
                    </div>
                    <div className="studio-log-line">
                      [close-out.sh] worktree /repo/.secondmate-worktrees/sm-seat-discounts torn down cleanly
                    </div>
                    <div className="studio-log-line studio-log-pass">
                      MERGED → origin/main (SM_DONE_MERGED:9f4c21e)
                    </div>
                  </>
                ) : (
                  step.outputLines.map((line, li) => (
                    <div
                      key={li}
                      className={
                        line.includes("[CONFIRMED]") || line.includes("TRIPWIRE") || line.includes('"fail"')
                          ? "studio-log-line studio-log-fail"
                          : line.includes('"pass"') || line.includes("KILLED") || line.includes("SM_DONE_REPORT")
                            ? "studio-log-line studio-log-pass"
                            : line.startsWith("HOLD ")
                              ? "studio-log-line studio-log-hold"
                              : "studio-log-line"
                      }
                    >
                      {line}
                    </div>
                  ))
                )}
              </div>
            </div>

            {/* Pinned Bottom Action / Note Bar (Fixed height, zero jump!) */}
            <div className="studio-footer-bar">
              <p className="studio-note-text">
                {showMergedTranscript
                  ? "Exact commit 9f4c21e integrated, attestation sealed, and isolated worktree torn down."
                  : step.note}
              </p>

              {isScenarioOne ? (
                <div className="studio-hold-actions">
                  {holdMerged ? (
                    <button
                      type="button"
                      className="studio-action-btn studio-action-reset"
                      data-testid="reset-hold-btn"
                      onClick={handleResetHold}
                    >
                      Reset hold
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="studio-action-btn studio-action-approve"
                      data-testid="approve-merge-btn"
                      onClick={handleApproveMerge}
                    >
                      Approve merge (9f4c21e)
                    </button>
                  )}
                </div>
              ) : null}
            </div>
          </div>
        </div>
      </div>

      {/* 3-Column Architectural Notes */}
      <div className="studio-notes-grid">
        <div className="studio-note-card">
          <h3>R1 Family Separation</h3>
          <p>
            <code>bin/models.py</code> enforces <code>maker.family != checker.family</code> with no
            override, breaking correlated self-review blind spots on every round.
          </p>
        </div>
        <div className="studio-note-card">
          <h3>Post-Diff Kernel Escalation</h3>
          <p>
            <code>bin/gate-kernel.py</code> inspects the real git diff outside the worktree and
            auto-escalates light tasks to <code>critical</code> when auth, CI, or sink hunks grow.
          </p>
        </div>
        <div className="studio-note-card">
          <h3>SHA-Pinned Human Holds</h3>
          <p>
            <code>bin/hold.py</code> binds every merge or handover approval to an immutable token and
            the exact reviewed commit SHA — any post-review edit invalidates the gate.
          </p>
        </div>
      </div>
    </div>
  );
}
