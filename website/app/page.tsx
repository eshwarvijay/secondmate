import Link from "next/link";
import { CopyButton } from "@/components/CopyButton";
import { HeroInstallTabs } from "@/components/HeroInstallTabs";
import { HeroSculpture } from "@/components/HeroSculpture";
import { SupervisorStudio } from "@/components/SupervisorStudio";
import { TelemetrySection } from "@/components/TelemetrySection";
import { TopologyTabs } from "@/components/TopologyTabs";
import { getCloneTelemetry, getPluginMeta } from "@/lib/repo";

const plugin = getPluginMeta();
const telemetry = getCloneTelemetry();

const HARNESS_PILLS = ["Claude Code", "Antigravity", "Pi", "Herdr", "Funes"] as const;
const RIVAL_FAMILIES = ["Claude", "Gemini", "OpenAI", "DeepSeek", "Qwen"] as const;
const QUICK_INSTALL_CMD =
  "claude plugin marketplace add eshwarvijay/secondmate && claude plugin install secondmate@secondmate";

export default function HomePage() {
  return (
    <>
      {/* Beat 1 — Asymmetric Split Hero */}
      <section className="hero-section">
        <div className="container hero-grid">
          <div className="hero-copy-col">
            <Link href="/changelog/" className="eyebrow-pill">
              <span className="eyebrow-dot" aria-hidden="true" />
              <span className="tabular">v{plugin.version}</span>
              <span className="eyebrow-sep" aria-hidden="true">
                ·
              </span>
              <span>What&rsquo;s new</span>
              <span className="eyebrow-arrow" aria-hidden="true">
                ›
              </span>
            </Link>

            <h1 className="hero-h1">
              One model writes.
              <br />
              <span className="hero-h1-dim">A rival breaks it.</span>
            </h1>

            <p className="hero-lede">
              An adaptive supervisor isolates your coding agent in a clean git worktree, pits a
              rival model family against every diff, and syncs team memory in the background.
              Nothing merges until the verification gate passes and you approve the exact SHA.
            </p>

            <HeroInstallTabs />
          </div>

          <div className="hero-visual-col">
            <HeroSculpture />
          </div>
        </div>
      </section>

      {/* Beat 2 — Monochrome Harness & Rival Model Strip */}
      <section className="strip-section" aria-label="Supported harnesses and model families">
        <div className="container strip-inner">
          <div className="strip-group">
            <span className="strip-label">HARNESSES &amp; COMPANIONS</span>
            <div className="strip-pills">
              {HARNESS_PILLS.map((item) => (
                <span key={item} className="strip-pill">
                  {item}
                </span>
              ))}
            </div>
          </div>

          <span className="strip-divider" aria-hidden="true" />

          <div className="strip-group">
            <span className="strip-label">RIVAL FAMILIES</span>
            <div className="strip-pills">
              {RIVAL_FAMILIES.map((item) => (
                <span key={item} className="strip-pill">
                  {item}
                </span>
              ))}
            </div>
          </div>
        </div>
      </section>

      {/* Beat 3 (#studio) — Interactive Live Supervisor Studio */}
      <section id="studio" className="page-section">
        <div className="container">
          <div className="section-header-centered">
            <p className="section-kicker">SUPERVISOR STUDIO</p>
            <h2 className="section-h2">Deterministic scripts. Adversarial judgment.</h2>
            <p className="section-sub">
              Inspect four real execution traces — from catching an unguarded negative-seat credit
              to post-diff kernel escalation, Round-3 oscillation pivots, and governed Funes
              handovers.
            </p>
          </div>

          <SupervisorStudio />
        </div>
      </section>

      {/* Beat 4 (#topology) — Theme-Synced System Topology Tabs */}
      <section id="topology" className="page-section section-bordered">
        <div className="container">
          <div className="section-header-centered">
            <p className="section-kicker">SYSTEM TOPOLOGY</p>
            <h2 className="section-h2">Every boundary lives on disk.</h2>
            <p className="section-sub">
              Worktree confinement, cross-family checker envelopes, exact-SHA verification, and
              attributed Funes session state are enforced by standalone CLI scripts — never left to
              prompt politeness.
            </p>
          </div>

          <TopologyTabs />
        </div>
      </section>

      {/* Beat 5 — Three Starter Commands + Interactive Live Install Telemetry */}
      <section className="page-section section-bordered">
        <div className="container">
          <TelemetrySection telemetry={telemetry} />
        </div>
      </section>

      {/* Beat 6 (#install) — Closing CTA Band */}
      <section id="install" className="closing-cta dot-grid-radial">
        <div className="container closing-cta-inner">
          <p className="section-kicker">READY IN 30 SECONDS</p>
          <h2 className="closing-h2">Get secondmate.</h2>
          <p className="closing-sub">
            Install once in Claude Code, Antigravity, or Pi, then run{" "}
            <code>/secondmate-doctor</code> to check companions and model tiers.
          </p>

          <div className="closing-cmd-bar">
            <div className="closing-cmd-scroll">
              <span className="hero-cmd-prompt" aria-hidden="true">
                $
              </span>
              <code>{QUICK_INSTALL_CMD}</code>
            </div>
            <CopyButton
              text={QUICK_INSTALL_CMD}
              label="Copy"
              copiedText="Copied"
              ariaLabel="Copy quick install command"
            />
          </div>

          <div className="closing-links">
            <Link href="/reference/" className="btn-solid">
              Read technical reference
            </Link>
            <Link href="/architecture/" className="btn-outline">
              Explore architecture
            </Link>
          </div>
        </div>
      </section>
    </>
  );
}
