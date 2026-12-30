"use client";

import { useEffect, useRef, useState } from "react";
import { cn } from "@/lib/utils";

/**
 * Zero-CLS 1-cell CSS Grid copy button.
 * Both `Copy` and `Copied` states occupy `grid-area: 1 / 1` simultaneously,
 * crossfading via `opacity` + `filter: blur(2px)` so button width and height
 * never change by even 0.1px on interaction.
 */
export function CopyButton({
  text,
  label = "Copy",
  copiedText = "Copied",
  ariaLabel,
  className,
}: {
  text: string;
  label?: string;
  copiedText?: string;
  ariaLabel?: string;
  className?: string;
}) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  const handleCopy = () => {
    setCopied(true);
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => {
      setCopied(false);
    }, 1600);

    try {
      if (navigator.clipboard?.writeText) {
        void navigator.clipboard.writeText(text).catch(() => {
          // Restricted clipboard context
        });
      }
    } catch {
      // Restricted clipboard context
    }
  };

  return (
    <button
      type="button"
      className={cn("sm-copy-btn", className)}
      data-copied={copied ? "true" : "false"}
      aria-label={ariaLabel ?? `${label} command`}
      onClick={handleCopy}
    >
      <span className="sm-copy-grid">
        <span className="sm-copy-layer sm-copy-idle" aria-hidden={copied}>
          <svg
            width="13"
            height="13"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <rect x="5.5" y="5.5" width="8" height="8" rx="1.5" />
            <path d="M10.5 3.5v-1A1.5 1.5 0 0 0 9 1H3.5A1.5 1.5 0 0 0 2 2.5V8a1.5 1.5 0 0 0 1.5 1.5h1" />
          </svg>
          <span>{label}</span>
        </span>
        <span className="sm-copy-layer sm-copy-done" aria-hidden={!copied}>
          <svg
            width="13"
            height="13"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <path d="m3 8.5 3.2 3.2L13 4.8" />
          </svg>
          <span>{copiedText}</span>
        </span>
      </span>
    </button>
  );
}
