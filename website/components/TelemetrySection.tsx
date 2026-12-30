"use client";

import { useRef, useState } from "react";
import type { CloneTelemetry } from "@/lib/repo";
import { CopyButton } from "@/components/CopyButton";

const STARTER_COMMANDS = [
  {
    cmd: "/loop-task <goal>",
    copy: "/loop-task ",
    title: "Ship a verified change",
    desc: "Isolates a maker worktree, pits a rival model family against the diff, runs verify-gate.sh, and holds on the exact SHA.",
  },
  {
    cmd: "/secondmate-reason <question>",
    copy: "/secondmate-reason ",
    title: "Think before touching code",
    desc: "Delegates root-cause investigation, plan critique, or pre-mortem analysis to a dedicated tool-free reasoning model.",
  },
  {
    cmd: "/secondmate-handover",
    copy: "/secondmate-handover",
    title: "Resume a teammate's session",
    desc: "Claims live active_owner state over Funes memory, builds a read-only verification pack behind hold.py, and activates cleanly.",
  },
] as const;

const W = 600;
const H = 220;
const PAD_L = 44;
const PAD_R = 18;
const PAD_T = 18;
const PAD_B = 30;
const PLOT_W = W - PAD_L - PAD_R;
const PLOT_H = H - PAD_T - PAD_B;
const BASE_Y = PAD_T + PLOT_H;

const fmtInt = new Intl.NumberFormat("en-US");

export function TelemetrySection({ telemetry }: { telemetry: CloneTelemetry }) {
  const { points, totalInstalls } = telemetry;
  const lastIdx = Math.max(0, points.length - 1);
  const [activeIdx, setActiveIdx] = useState<number>(lastIdx);
  const svgRef = useRef<SVGSVGElement | null>(null);

  const maxCum = Math.max(totalInstalls, points[lastIdx]?.cumulative ?? 1, 1);

  const xFor = (i: number): number =>
    points.length > 1 ? PAD_L + (PLOT_W * i) / (points.length - 1) : PAD_L + PLOT_W / 2;
  const yFor = (val: number): number => PAD_T + PLOT_H - (PLOT_H * val) / maxCum;

  const coords = points.map((p, i) => ({
    x: xFor(i),
    y: yFor(p.cumulative),
  }));

  const linePath =
    coords.length > 0
      ? coords
          .map((c, i) => `${i === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`)
          .join(" ")
      : "";

  const areaPath =
    coords.length > 0
      ? `${linePath} L${coords[coords.length - 1].x.toFixed(1)},${BASE_Y} L${coords[0].x.toFixed(1)},${BASE_Y} Z`
      : "";

  const updateFromClientX = (clientX: number) => {
    const el = svgRef.current;
    if (!el || points.length === 0) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return;
    const svgX = ((clientX - rect.left) / rect.width) * W;
    const ratio = Math.max(0, Math.min(1, (svgX - PAD_L) / PLOT_W));
    const idx = Math.round(ratio * lastIdx);
    setActiveIdx(idx);
  };

  const handleKeyDown = (e: React.KeyboardEvent<SVGSVGElement>) => {
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      setActiveIdx((i) => Math.max(0, i - 1));
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      setActiveIdx((i) => Math.min(lastIdx, i + 1));
    } else if (e.key === "Home") {
      e.preventDefault();
      setActiveIdx(0);
    } else if (e.key === "End") {
      e.preventDefault();
      setActiveIdx(lastIdx);
    }
  };

  const activePoint = points[activeIdx] ?? {
    date: "—",
    daily: 0,
    cumulative: totalInstalls,
  };
  const activeCoord = coords[activeIdx] ?? { x: PAD_L + PLOT_W, y: PAD_T };

  const midVal = Math.round(maxCum / 2);

  return (
    <div className="telemetry-split">
      {/* Left column: 3 Starter Commands */}
      <div className="starter-col">
        <div className="section-head-compact">
          <p className="section-kicker">THREE COMMANDS</p>
          <h2 className="section-h2">Zero workflow ceremony.</h2>
          <p className="section-sub">
            Start inside your existing coding session — Secondmate handles worktrees, rival review,
            and background memory sync automatically.
          </p>
        </div>

        <div className="starter-cards">
          {STARTER_COMMANDS.map((item) => (
            <div key={item.cmd} className="starter-card">
              <div className="starter-card-top">
                <code className="starter-cmd">{item.cmd}</code>
                <CopyButton
                  text={item.copy}
                  label="Copy"
                  copiedText="Copied"
                  ariaLabel={`Copy ${item.cmd}`}
                />
              </div>
              <p className="starter-card-title">{item.title}</p>
              <p className="starter-card-desc">{item.desc}</p>
            </div>
          ))}
        </div>
      </div>

      {/* Right column: Interactive Live Install Telemetry Scrubber */}
      <div className="telemetry-card" data-testid="telemetry-card">
        <div className="telemetry-header">
          <div>
            <p className="section-kicker">LIVE REPOSITORY TELEMETRY</p>
            <div className="telemetry-total-row">
              <span className="telemetry-total-num tabular">
                {fmtInt.format(totalInstalls)}
              </span>
              <span className="telemetry-total-label">cumulative git clones / installs</span>
            </div>
          </div>

          <div className="telemetry-readout tabular" data-testid="telemetry-readout">
            <span className="telemetry-date">{activePoint.date}</span>
            <span className="telemetry-metrics">
              <strong className="telemetry-cum">{`${fmtInt.format(activePoint.cumulative)} total`}</strong>
              <span className="telemetry-daily">{`+${fmtInt.format(activePoint.daily)}/d`}</span>
            </span>
          </div>
        </div>

        <div className="telemetry-chart-frame">
          <svg
            ref={svgRef}
            viewBox={`0 0 ${W} ${H}`}
            className="telemetry-svg"
            data-testid="telemetry-scrubber-svg"
            role="slider"
            tabIndex={0}
            aria-label="Scrub daily Secondmate install history"
            aria-valuemin={0}
            aria-valuemax={lastIdx}
            aria-valuenow={activeIdx}
            aria-valuetext={`${activePoint.date}: ${activePoint.cumulative} cumulative installs, +${activePoint.daily} daily`}
            onPointerDown={(e) => {
              updateFromClientX(e.clientX);
            }}
            onPointerMove={(e) => {
              updateFromClientX(e.clientX);
            }}
            onPointerLeave={() => {
              setActiveIdx(lastIdx);
            }}
            onKeyDown={handleKeyDown}
          >
            <defs>
              <linearGradient id="sm-telemetry-fill" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="currentColor" stopOpacity="0.14" />
                <stop offset="100%" stopColor="currentColor" stopOpacity="0.0" />
              </linearGradient>
            </defs>

            {/* Horizontal reference hairlines */}
            <line
              x1={PAD_L}
              y1={PAD_T}
              x2={W - PAD_R}
              y2={PAD_T}
              className="telemetry-grid-line"
            />
            <line
              x1={PAD_L}
              y1={yFor(midVal)}
              x2={W - PAD_R}
              y2={yFor(midVal)}
              className="telemetry-grid-line"
            />
            <line
              x1={PAD_L}
              y1={BASE_Y}
              x2={W - PAD_R}
              y2={BASE_Y}
              className="telemetry-axis-line"
            />

            {/* Y-axis labels */}
            <text x={PAD_L - 8} y={PAD_T + 4} textAnchor="end" className="telemetry-axis-text">
              {fmtInt.format(maxCum)}
            </text>
            <text
              x={PAD_L - 8}
              y={yFor(midVal) + 4}
              textAnchor="end"
              className="telemetry-axis-text"
            >
              {fmtInt.format(midVal)}
            </text>
            <text x={PAD_L - 8} y={BASE_Y + 4} textAnchor="end" className="telemetry-axis-text">
              0
            </text>

            {/* X-axis endpoints */}
            {points.length > 0 ? (
              <>
                <text x={PAD_L} y={H - 8} textAnchor="start" className="telemetry-axis-text">
                  {points[0].date}
                </text>
                <text x={W - PAD_R} y={H - 8} textAnchor="end" className="telemetry-axis-text">
                  {points[lastIdx].date}
                </text>
              </>
            ) : null}

            {/* Functional data paths — zero mount animation */}
            <path d={areaPath} fill="url(#sm-telemetry-fill)" />
            <path d={linePath} fill="none" className="telemetry-line" />

            {/* 1:1 instant scrub hairline + marker */}
            <line
              x1={activeCoord.x}
              y1={PAD_T}
              x2={activeCoord.x}
              y2={BASE_Y}
              className="telemetry-scrub-line"
            />
            <circle
              cx={activeCoord.x}
              cy={activeCoord.y}
              r="4"
              className="telemetry-scrub-dot"
            />
          </svg>
        </div>

        <div className="telemetry-footer tabular">
          <span>Source: .github/clone-history.json ({points.length} tracked days)</span>
          <span>Scrub or press ← / → to inspect</span>
        </div>
      </div>
    </div>
  );
}
