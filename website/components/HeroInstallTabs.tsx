"use client";

import { useRef, useState } from "react";
import { CopyButton } from "@/components/CopyButton";

interface HarnessConfig {
  id: string;
  label: string;
  lines: [string, string];
  copyCommand: string;
  caption: string;
}

const HARNESSES: readonly HarnessConfig[] = [
  {
    id: "claude",
    label: "Claude Code",
    lines: [
      "claude plugin marketplace add eshwarvijay/secondmate",
      "claude plugin install secondmate@secondmate",
    ],
    copyCommand:
      "claude plugin marketplace add eshwarvijay/secondmate && claude plugin install secondmate@secondmate",
    caption: "Installs slash commands, PreToolUse scope-guard, and SessionStart hooks.",
  },
  {
    id: "agy",
    label: "Antigravity",
    lines: [
      "agy plugin install https://github.com/eshwarvijay/secondmate",
      "# then run /secondmate-doctor to verify companions",
    ],
    copyCommand: "agy plugin install https://github.com/eshwarvijay/secondmate",
    caption: "Native Antigravity plugin with shared Funes handover and adaptive lanes.",
  },
  {
    id: "pi",
    label: "Pi",
    lines: [
      "pi install git:github.com/eshwarvijay/secondmate && /secondmate-doctor",
      "# pairs with scope-guard-extension.ts for isolated makers",
    ],
    copyCommand: "pi install git:github.com/eshwarvijay/secondmate && /secondmate-doctor",
    caption: "Multi-provider CLI harness for cross-family R1 review and Plan-of-3.",
  },
];

const TAB_INSETS: readonly string[] = [
  "inset(0 66.667% 0 0 round 6px)",
  "inset(0 33.333% 0 33.333% round 6px)",
  "inset(0 0% 0 66.667% round 6px)",
];

export function HeroInstallTabs() {
  const [active, setActive] = useState(0);
  const btnRefs = useRef<(HTMLButtonElement | null)[]>([]);

  const selectIndex = (next: number, focusButton = false) => {
    const clamped = ((next % HARNESSES.length) + HARNESSES.length) % HARNESSES.length;
    setActive(clamped);
    if (focusButton) {
      btnRefs.current[clamped]?.focus();
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "ArrowRight") {
      e.preventDefault();
      selectIndex(active + 1, true);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      selectIndex(active - 1, true);
    } else if (e.key === "Home") {
      e.preventDefault();
      selectIndex(0, true);
    } else if (e.key === "End") {
      e.preventDefault();
      selectIndex(HARNESSES.length - 1, true);
    }
  };

  const current = HARNESSES[active];

  return (
    <div className="hero-install-widget" data-testid="hero-install-widget">
      <div className="clip-tabs-shell clip-tabs-3" onKeyDown={handleKeyDown}>
        <div
          className="clip-tabs-base"
          role="tablist"
          aria-label="Select coding agent harness"
        >
          {HARNESSES.map((h, idx) => (
            <button
              key={h.id}
              ref={(el) => {
                btnRefs.current[idx] = el;
              }}
              type="button"
              role="tab"
              id={`harness-tab-${h.id}`}
              data-testid={`harness-tab-${h.id}`}
              aria-selected={active === idx}
              aria-controls="harness-command-panel"
              tabIndex={active === idx ? 0 : -1}
              className="clip-tab-btn"
              onClick={() => selectIndex(idx)}
            >
              {h.label}
            </button>
          ))}
        </div>

        <div
          className="clip-tabs-overlay"
          aria-hidden="true"
          style={{ clipPath: TAB_INSETS[active] }}
        >
          {HARNESSES.map((h) => (
            <span key={h.id} className="clip-tab-active-pill">
              {h.label}
            </span>
          ))}
        </div>
      </div>

      <div
        id="harness-command-panel"
        role="tabpanel"
        aria-labelledby={`harness-tab-${current.id}`}
        className="hero-cmd-box"
      >
        <div className="hero-cmd-scroll">
          <div className="hero-cmd-line">
            <span className="hero-cmd-prompt" aria-hidden="true">
              $
            </span>
            <code>{current.lines[0]}</code>
          </div>
          <div
            className={
              current.lines[1].startsWith("#")
                ? "hero-cmd-line hero-cmd-comment"
                : "hero-cmd-line"
            }
          >
            <span className="hero-cmd-prompt" aria-hidden="true">
              {current.lines[1].startsWith("#") ? " " : "$"}
            </span>
            <code>{current.lines[1]}</code>
          </div>
        </div>

        <CopyButton
          text={current.copyCommand}
          label="Copy"
          copiedText="Copied"
          ariaLabel={`Copy ${current.label} install command`}
          className="hero-copy-btn"
        />
      </div>

      <p className="hero-cmd-caption">{current.caption}</p>
    </div>
  );
}
