"use client";

import { useState } from "react";
import { assetPath } from "@/lib/utils";

interface TopologyDiagram {
  id: string;
  label: string;
  caption: string;
  lightSrc: string;
  darkSrc: string;
  alt: string;
}

const DIAGRAMS: readonly TopologyDiagram[] = [
  {
    id: "rival",
    label: "Rival Maker/Checker Loop",
    caption:
      "Supervisor isolates Maker in a linked git worktree, runs an edit-locked cross-family Checker, verifies exact SHA in verify-gate.sh, and parks on hold.py.",
    lightSrc: assetPath("/diagrams/arch-rival-loop-light.svg"),
    darkSrc: assetPath("/diagrams/arch-rival-loop-dark.svg"),
    alt: "Rival Maker and Checker loop schematic: isolated git worktree, Round 1 rival catch, Round 2 scoped re-review, verify-gate.sh exact SHA check, and human hold.",
  },
  {
    id: "adaptive",
    label: "Adaptive 4-Lane Dispatch",
    caption:
      "Tasks route dynamically across Surgical fast lane, read-only Spike/Audit verification, Plan-of-3 blind synthesis, and Round-3 clean-slate oscillation pivots.",
    lightSrc: assetPath("/diagrams/arch-adaptive-dispatch-light.svg"),
    darkSrc: assetPath("/diagrams/arch-adaptive-dispatch-dark.svg"),
    alt: "Adaptive Supervisor 4-lane routing schematic across Surgical, Spike/Audit, Standard/Critical Plan-of-3, and Round-3 forward clean-slate pivot.",
  },
  {
    id: "funes",
    label: "Shared Funes Memory",
    caption:
      "Claude Code, Antigravity, and Pi push attributed session traces in the background, arbitrate live active_owner claims, and gate handovers behind hold.py.",
    lightSrc: assetPath("/diagrams/arch-funes-memory-light.svg"),
    darkSrc: assetPath("/diagrams/arch-funes-memory-dark.svg"),
    alt: "Shared Funes Team Memory and Governed Handover schematic across Claude Code, Pi, and Antigravity.",
  },
];

const TOPOLOGY_INSETS: readonly string[] = [
  "inset(0 66.667% 0 0 round 6px)",
  "inset(0 33.333% 0 33.333% round 6px)",
  "inset(0 0% 0 66.667% round 6px)",
];

export function TopologyTabs() {
  const [active, setActive] = useState(0);
  const current = DIAGRAMS[active];

  return (
    <div className="topology-block">
      <div className="topology-controls-row">
        <div className="clip-tabs-shell clip-tabs-3 topology-tabs-shell">
          <div
            className="clip-tabs-base"
            role="tablist"
            aria-label="System topology schematics"
          >
            {DIAGRAMS.map((d, idx) => (
              <button
                key={d.id}
                type="button"
                role="tab"
                aria-selected={active === idx}
                data-testid={`topology-tab-${idx + 1}`}
                className="clip-tab-btn"
                onClick={() => setActive(idx)}
              >
                {d.label}
              </button>
            ))}
          </div>
          <div
            className="clip-tabs-overlay"
            aria-hidden="true"
            style={{ clipPath: TOPOLOGY_INSETS[active] }}
          >
            {DIAGRAMS.map((d) => (
              <span key={d.id} className="clip-tab-active-pill">
                {d.label}
              </span>
            ))}
          </div>
        </div>
      </div>

      <p className="topology-caption">{current.caption}</p>

      {/* Explicit aspect-ratio: 1038 / 436 reserves identical pixel dimensions across all 3 diagrams and both themes */}
      <div className="topology-frame" data-testid="topology-diagram-frame">
        {DIAGRAMS.map((d, idx) => {
          const isCurrent = active === idx;
          return (
            <div
              key={d.id}
              className="topology-slide"
              data-active={isCurrent ? "true" : "false"}
              aria-hidden={!isCurrent}
            >
              <img
                src={d.lightSrc}
                alt={d.alt}
                width={1038}
                height={436}
                loading="lazy"
                decoding="async"
                className="topology-svg topology-svg-light"
              />
              <img
                src={d.darkSrc}
                alt={d.alt}
                width={1038}
                height={436}
                loading="lazy"
                decoding="async"
                className="topology-svg topology-svg-dark"
              />
            </div>
          );
        })}
      </div>
    </div>
  );
}
