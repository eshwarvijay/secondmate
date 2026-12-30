"use client";

import { useEffect, useRef, useState } from "react";
import {
  motion,
  useMotionValue,
  useReducedMotion,
  useSpring,
  useTransform,
} from "motion/react";
import { assetPath } from "@/lib/utils";

/**
 * Spring-smoothed layered architectural control-plane sculpture +
 * interruptible centered 15s topology film modal.
 *
 * - Uses Motion `useMotionValue` + `useSpring` (`stiffness: 120, damping: 18`)
 *   + `useTransform` on compositor transforms only; disabled cleanly under
 *   `prefers-reduced-motion: reduce`.
 * - Modal uses asymmetric CSS transitions (`220ms` enter / `160ms` exit) from
 *   `scale(0.96)` + `opacity: 0` (`transform-origin: center`) and sets
 *   `pointer-events: none` immediately on `open === false` so clicks behind
 *   the modal never block during exit.
 */
export function HeroSculpture() {
  const shouldReduceMotion = useReducedMotion();
  const stageRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);

  const [modalOpen, setModalOpen] = useState(false);
  const [hasOpened, setHasOpened] = useState(false);
  const [theme, setTheme] = useState<"light" | "dark">("light");

  const pointerX = useMotionValue(0);
  const pointerY = useMotionValue(0);

  const smoothX = useSpring(pointerX, { stiffness: 120, damping: 18 });
  const smoothY = useSpring(pointerY, { stiffness: 120, damping: 18 });

  const rotateY = useTransform(smoothX, [-0.5, 0.5], [-4.5, 4.5]);
  const rotateX = useTransform(smoothY, [-0.5, 0.5], [4.5, -4.5]);
  const layer1X = useTransform(smoothX, [-0.5, 0.5], [-4, 4]);
  const layer1Y = useTransform(smoothY, [-0.5, 0.5], [-3, 3]);
  const layer2X = useTransform(smoothX, [-0.5, 0.5], [-8, 8]);
  const layer2Y = useTransform(smoothY, [-0.5, 0.5], [-5, 5]);
  const layer3X = useTransform(smoothX, [-0.5, 0.5], [-5, 5]);
  const layer3Y = useTransform(smoothY, [-0.5, 0.5], [-4, 4]);

  useEffect(() => {
    const readCurrentTheme = () =>
      document.documentElement.dataset.theme === "dark" ? "dark" : "light";
    setTheme(readCurrentTheme());

    const onThemeChange = () => {
      setTheme(readCurrentTheme());
    };
    window.addEventListener("sm-theme-change", onThemeChange);
    return () => window.removeEventListener("sm-theme-change", onThemeChange);
  }, []);

  const closeModal = () => {
    setModalOpen(false);
    if (videoRef.current) {
      videoRef.current.pause();
    }
    triggerRef.current?.focus({ preventScroll: true });
  };

  const openModal = () => {
    const activeTheme =
      typeof document !== "undefined" && document.documentElement.dataset.theme === "dark"
        ? "dark"
        : "light";
    setTheme(activeTheme);
    setHasOpened(true);
    setModalOpen(true);
  };

  useEffect(() => {
    if (!modalOpen) return;
    if (videoRef.current) {
      videoRef.current.play().catch(() => {
        // Autoplay policy guard
      });
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        closeModal();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [modalOpen]);

  const handlePointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (shouldReduceMotion || !stageRef.current) return;
    const rect = stageRef.current.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    const nx = (e.clientX - rect.left) / rect.width - 0.5;
    const ny = (e.clientY - rect.top) / rect.height - 0.5;
    pointerX.set(Math.max(-0.5, Math.min(0.5, nx)));
    pointerY.set(Math.max(-0.5, Math.min(0.5, ny)));
  };

  const handlePointerLeave = () => {
    pointerX.set(0);
    pointerY.set(0);
  };

  const videoSrc =
    theme === "dark"
      ? assetPath("/videos/secondmate-hero-dark.mp4")
      : assetPath("/videos/secondmate-hero-light.mp4");

  return (
    <>
      <div
        ref={stageRef}
        className="hero-stage dot-grid-radial"
        onPointerMove={handlePointerMove}
        onPointerLeave={handlePointerLeave}
      >
        <div className="sculpture-perspective">
          <motion.div
            className="sculpture-stack"
            style={
              shouldReduceMotion
                ? undefined
                : {
                    rotateX,
                    rotateY,
                  }
            }
          >
            {/* Layer 1: Adaptive Supervisor Node */}
            <motion.div
              className="sculpture-card sculpture-supervisor"
              style={shouldReduceMotion ? undefined : { x: layer1X, y: layer1Y }}
            >
              <div className="sculpture-card-top">
                <span className="sculpture-kicker">ADAPTIVE SUPERVISOR</span>
                <span className="sculpture-badge sculpture-badge-neutral tabular">
                  R1 · zai ≠ qwen
                </span>
              </div>
              <div className="sculpture-row-main">
                <span className="sculpture-mono-title">gate-kernel.py verify-diff</span>
                <span className="sculpture-meta tabular">tier: critical</span>
              </div>
            </motion.div>

            {/* Hairline SVG bus connecting Supervisor -> Maker & Checker */}
            <svg
              className="sculpture-wires"
              viewBox="0 0 400 28"
              fill="none"
              aria-hidden="true"
            >
              <path
                d="M200 0v12M200 12H96v16M200 12h104v16"
                stroke="currentColor"
                strokeWidth="1"
              />
              <circle cx="200" cy="12" r="2.2" fill="currentColor" />
            </svg>

            {/* Layer 2: Split Worktree Maker + Edit-Locked Rival Checker */}
            <motion.div
              className="sculpture-split"
              style={shouldReduceMotion ? undefined : { x: layer2X, y: layer2Y }}
            >
              <div className="sculpture-card sculpture-pane">
                <div className="sculpture-card-top">
                  <span className="sculpture-kicker">WORKTREE MAKER</span>
                  <span className="sculpture-dot sculpture-dot-neutral" aria-hidden="true" />
                </div>
                <p className="sculpture-mono-title">sm/seat-discounts</p>
                <p className="sculpture-detail">glm-5.3 · scope-guard: locked</p>
                <div className="sculpture-stat-row tabular">
                  <span>src/billing/seats.py</span>
                  <span className="sculpture-diff">+48 −6</span>
                </div>
              </div>

              <div className="sculpture-card sculpture-pane sculpture-pane-rival">
                <div className="sculpture-card-top">
                  <span className="sculpture-kicker">RIVAL CHECKER</span>
                  <span className="sculpture-badge sculpture-badge-pass">PASS · R2</span>
                </div>
                <p className="sculpture-mono-title">qwen3-coder-next</p>
                <p className="sculpture-detail">edit-locked · redteam + qa</p>
                <div className="sculpture-stat-row tabular">
                  <span>verdict.py</span>
                  <span>0 confirmed</span>
                </div>
              </div>
            </motion.div>

            {/* Hairline SVG bus converging Maker & Checker -> SHA Hold */}
            <svg
              className="sculpture-wires"
              viewBox="0 0 400 28"
              fill="none"
              aria-hidden="true"
            >
              <path
                d="M96 0v14h104M304 0v14H200M200 14v14"
                stroke="currentColor"
                strokeWidth="1"
              />
              <circle cx="200" cy="14" r="2.2" fill="currentColor" />
            </svg>

            {/* Layer 3: Exact-SHA Gate & Human Hold Latch */}
            <motion.div
              className="sculpture-card sculpture-hold"
              style={shouldReduceMotion ? undefined : { x: layer3X, y: layer3Y }}
            >
              <div className="sculpture-card-top">
                <span className="sculpture-kicker">SHA-PINNED HUMAN HOLD</span>
                <span className="sculpture-badge sculpture-badge-hold tabular">
                  SHA 9f4c21e
                </span>
              </div>
              <div className="sculpture-row-main">
                <span className="sculpture-mono-title">verify-gate.sh → hold.py</span>
                <span className="sculpture-meta tabular">token=8f2a…</span>
              </div>
            </motion.div>
          </motion.div>
        </div>

        <div className="sculpture-footer">
          <button
            ref={triggerRef}
            type="button"
            className="film-trigger-btn"
            data-testid="open-topology-film"
            onClick={openModal}
          >
            <span className="film-play-glyph" aria-hidden="true">
              ▶
            </span>
            <span>Watch 15s topology film</span>
          </button>
        </div>
      </div>

      {/* Centered Topology Film Modal — stays mounted with data-open for smooth, interruptible CSS transitions and instant pointer-events: none on close */}
      <div
        className="film-modal-backdrop"
        data-open={modalOpen ? "true" : "false"}
        data-testid="topology-film-backdrop"
        aria-hidden={!modalOpen}
        onClick={(e) => {
          if (e.target === e.currentTarget) {
            closeModal();
          }
        }}
      >
        <div
          role="dialog"
          aria-modal={modalOpen ? "true" : undefined}
          aria-label="Secondmate 15-second control-plane topology film"
          className="film-modal-dialog"
          data-testid="topology-film-dialog"
        >
          <div className="film-modal-header">
            <div className="film-modal-title-group">
              <span className="film-modal-kicker">TOPOLOGY FILM</span>
              <span className="film-modal-sub tabular">15s · Adaptive Dispatch · Rival Loop · Funes</span>
            </div>
            <button
              ref={closeBtnRef}
              type="button"
              className="film-modal-close"
              onClick={closeModal}
              aria-label="Close topology film modal"
              tabIndex={modalOpen ? 0 : -1}
            >
              Esc ✕
            </button>
          </div>

          <div className="film-video-frame">
            {hasOpened ? (
              <video
                ref={videoRef}
                key={videoSrc}
                src={videoSrc}
                controls
                playsInline
                autoPlay
                muted
                loop
                className="film-video"
              />
            ) : null}
          </div>
        </div>
      </div>
    </>
  );
}
