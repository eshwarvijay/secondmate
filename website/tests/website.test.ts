import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import { assetPath, cn } from "../lib/utils";
import {
  renderInline,
  renderMarkdown,
  rewriteHref,
  slugify,
} from "../lib/markdown";
import {
  getBinScriptCount,
  getCloneCount,
  getCloneTelemetry,
  getPluginMeta,
  requireMarker,
} from "../lib/repo";
import {
  getArchitectureDoc,
  getChangelogDoc,
  getReferenceDoc,
  isMitLicensed,
  splitLeadingH1,
} from "../lib/parse";

const WEBSITE_ROOT = fs.existsSync(path.join(process.cwd(), "app", "globals.css"))
  ? process.cwd()
  : path.join(process.cwd(), "website");

function withBasePath<T>(value: string | undefined, fn: () => T): T {
  const prev = process.env.NEXT_PUBLIC_BASE_PATH;
  if (value === undefined) {
    delete process.env.NEXT_PUBLIC_BASE_PATH;
  } else {
    process.env.NEXT_PUBLIC_BASE_PATH = value;
  }
  try {
    return fn();
  } finally {
    if (prev === undefined) {
      delete process.env.NEXT_PUBLIC_BASE_PATH;
    } else {
      process.env.NEXT_PUBLIC_BASE_PATH = prev;
    }
  }
}

test("cn filters falsy inputs and joins class names cleanly", () => {
  assert.equal(cn("btn", undefined, false, null, "", "btn-solid"), "btn btn-solid");
  assert.equal(cn(undefined, false, null), "");
});

test("assetPath normalizes slashes, applies NEXT_PUBLIC_BASE_PATH, and stays idempotent", () => {
  withBasePath("", () => {
    assert.equal(
      assetPath("/videos/secondmate-hero-dark.mp4"),
      "/videos/secondmate-hero-dark.mp4",
    );
    assert.equal(assetPath("diagrams/foo.svg"), "/diagrams/foo.svg");
  });

  withBasePath("/secondmate", () => {
    assert.equal(
      assetPath("/videos/secondmate-hero-dark.mp4"),
      "/secondmate/videos/secondmate-hero-dark.mp4",
    );
    assert.equal(
      assetPath("diagrams/foo.svg"),
      "/secondmate/diagrams/foo.svg",
    );
    // Idempotent when already prefixed — zero /secondmate/secondmate/ double-prefixing
    assert.equal(
      assetPath("/secondmate/videos/secondmate-hero-dark.mp4"),
      "/secondmate/videos/secondmate-hero-dark.mp4",
    );
    assert.equal(assetPath("/secondmate"), "/secondmate");
  });

  withBasePath("/secondmate/", () => {
    assert.equal(
      assetPath("/videos/secondmate-hero-light.mp4"),
      "/secondmate/videos/secondmate-hero-light.mp4",
    );
  });
});

test("slugify produces GitHub-compatible heading anchors", () => {
  assert.equal(slugify("What's inside (`skills/`, `hooks/`, `bin/*`)"), "whats-inside-skills-hooks-bin");
  assert.equal(slugify("What's inside"), "whats-inside");
  assert.equal(
    slugify("Scope-guard heuristic limitations & kernel sandbox"),
    "scope-guard-heuristic-limitations--kernel-sandbox",
  );
  assert.equal(slugify("<span>Hello</span> `World`"), "hello-world");
});

test("rewriteHref and renderMarkdown rewrite repo links under NEXT_PUBLIC_BASE_PATH", async () => {
  const prev = process.env.NEXT_PUBLIC_BASE_PATH;
  process.env.NEXT_PUBLIC_BASE_PATH = "/secondmate";
  try {
    assert.deepEqual(rewriteHref("README.md"), { href: "/secondmate/", external: false });
    assert.deepEqual(rewriteHref("../README.md"), { href: "/secondmate/", external: false });
    assert.deepEqual(rewriteHref("docs/REFERENCE.md"), {
      href: "/secondmate/reference/",
      external: false,
    });
    assert.deepEqual(rewriteHref("REFERENCE.md"), {
      href: "/secondmate/reference/",
      external: false,
    });
    assert.deepEqual(rewriteHref("docs/REFERENCE.md#model-tiers"), {
      href: "/secondmate/reference/#model-tiers",
      external: false,
    });
    assert.deepEqual(rewriteHref("docs/ARCHITECTURE.md"), {
      href: "/secondmate/architecture/",
      external: false,
    });
    assert.deepEqual(rewriteHref("ARCHITECTURE.md"), {
      href: "/secondmate/architecture/",
      external: false,
    });
    assert.deepEqual(rewriteHref("CHANGELOG.md"), {
      href: "/secondmate/changelog/",
      external: false,
    });
    assert.deepEqual(rewriteHref("bin/hold.py"), {
      href: "https://github.com/eshwarvijay/secondmate/blob/main/bin/hold.py",
      external: true,
    });

    const mdSource = [
      "## Overview",
      "",
      "See [Ref](docs/REFERENCE.md#model-tiers), [Arch](ARCHITECTURE.md), [Changes](../CHANGELOG.md), [Home](../README.md), and [Script](bin/hold.py).",
      "",
      "## Overview",
      "",
      "| Col A | Col B |",
      "|---|---|",
      "| 1 | 2 |",
    ].join("\n");

    const { html, toc } = await renderMarkdown(mdSource);
    assert.ok(html.includes('href="/secondmate/reference/#model-tiers"'));
    assert.ok(html.includes('href="/secondmate/architecture/"'));
    assert.ok(html.includes('href="/secondmate/changelog/"'));
    assert.ok(html.includes('href="/secondmate/"'));
    assert.ok(!html.includes("/secondmate/secondmate/"));

    // Internal doc links must NOT open in a new tab; GitHub blob links MUST carry target="_blank"
    assert.match(html, /<a href="\/secondmate\/reference\/#model-tiers">Ref<\/a>/);
    assert.match(
      html,
      /<a href="https:\/\/github\.com\/eshwarvijay\/secondmate\/blob\/main\/bin\/hold\.py" target="_blank" rel="noopener noreferrer">Script<\/a>/,
    );

    // Duplicate headings receive deduplicated slugs and populate TOC
    assert.ok(html.includes('<h2 id="overview">'));
    assert.ok(html.includes('<h2 id="overview-1">'));
    assert.equal(toc.length, 2);
    assert.equal(toc[0].slug, "overview");
    assert.equal(toc[1].slug, "overview-1");

    // Tables are wrapped in .table-wrap for 320px horizontal scroll safety
    assert.ok(html.includes('<div class="table-wrap"><table>'));

    const inlineHtml = renderInline("Read [`docs/REFERENCE.md`](docs/REFERENCE.md)");
    assert.ok(inlineHtml.includes('href="/secondmate/reference/"'));
  } finally {
    if (prev === undefined) {
      delete process.env.NEXT_PUBLIC_BASE_PATH;
    } else {
      process.env.NEXT_PUBLIC_BASE_PATH = prev;
    }
  }
});

test("markdown renderer neutralizes raw HTML and executable URI schemes", async () => {
  assert.deepEqual(rewriteHref("javascript:alert(1)"), { href: "#", external: false });
  assert.deepEqual(rewriteHref("JAVASCRIPT:alert(1)"), { href: "#", external: false });
  assert.deepEqual(rewriteHref("data:text/html,<script>alert(1)</script>"), {
    href: "#",
    external: false,
  });
  assert.deepEqual(rewriteHref("vbscript:msgbox(1)"), { href: "#", external: false });

  const hostile = [
    "## Heading \"quote\" <script>alert(1)</script>",
    "",
    "<script>alert(1)</script>",
    "",
    "[js](javascript:alert(1))",
    "[data-html](data:text/html,<script>alert(1)</script>)",
    "[data-svg](data:image/svg+xml,<svg onload=alert(1)>)",
    "[vbs](vbscript:msgbox(1))",
  ].join("\n");

  const { html } = await renderMarkdown(hostile);
  assert.ok(!html.includes("<script>"));
  assert.ok(html.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));
  assert.ok(!/href="javascript:/i.test(html));
  assert.ok(!/href="data:/i.test(html));
  assert.ok(!/href="vbscript:/i.test(html));
  // Heading id has no unescaped quotes or angle brackets
  assert.match(html, /<h2 id="[a-z0-9-]+">/);
});

test("renderMarkdown renders mermaid code fences to inline SVG at build time", async () => {
  const { html } = await renderMarkdown("```mermaid\nflowchart LR\n  Maker --> Checker\n```\n");
  assert.ok(
    html.includes("<svg") && html.includes("Maker"),
    `expected rendered inline <svg> containing node label, got: ${html.slice(0, 200)}`,
  );
});

test("repo.ts loads deterministic plugin metadata, clone telemetry, bin script count, and requireMarker", () => {
  const meta = getPluginMeta();
  assert.equal(meta.name, "secondmate");
  assert.equal(meta.version, "0.1.66");
  assert.match(meta.homepage, /github\.com\/eshwarvijay\/secondmate/);

  const count = getCloneCount();
  assert.ok(count >= 4850, `expected clone count >= 4850, got ${count}`);

  const telemetry = getCloneTelemetry();
  assert.ok(telemetry.totalInstalls >= 4850);
  assert.ok(telemetry.points.length >= 100);

  let prevCum = -1;
  let prevDate = "";
  for (const pt of telemetry.points) {
    assert.ok(pt.date > prevDate, `dates not strictly sorted at ${pt.date}`);
    assert.ok(pt.daily >= 0);
    assert.ok(
      pt.cumulative >= prevCum,
      `cumulative decreased from ${prevCum} to ${pt.cumulative}`,
    );
    prevDate = pt.date;
    prevCum = pt.cumulative;
  }
  assert.equal(
    telemetry.points[telemetry.points.length - 1].cumulative,
    telemetry.totalInstalls,
  );

  const binCount = getBinScriptCount();
  assert.ok(binCount >= 60, `expected >= 60 bin scripts, got ${binCount}`);

  assert.equal(requireMarker("alpha beta gamma", "beta", "doc.md"), 6);
  assert.throws(
    () => requireMarker("alpha gamma", "MISSING_TOKEN", "README.md"),
    /could not find marker "MISSING_TOKEN" in README\.md/,
  );
});

test("parse.ts extracts leading H1 titles cleanly with fallback support", () => {
  const refDoc = getReferenceDoc();
  assert.ok(refDoc.title.toLowerCase().includes("reference"));
  assert.ok(refDoc.bodyMarkdown.length > 1000);
  assert.ok(!refDoc.bodyMarkdown.trimStart().startsWith("# "));

  const archDoc = getArchitectureDoc();
  assert.ok(archDoc.title.toLowerCase().includes("architecture"));
  assert.ok(archDoc.bodyMarkdown.length > 1000);
  assert.ok(!archDoc.bodyMarkdown.trimStart().startsWith("# "));

  const changelogDoc = getChangelogDoc();
  assert.equal(changelogDoc.title, "Changelog");
  assert.ok(changelogDoc.bodyMarkdown.includes("## 0.1.66"));
  assert.ok(!changelogDoc.bodyMarkdown.trimStart().startsWith("# "));

  assert.equal(isMitLicensed(), true);

  assert.deepEqual(splitLeadingH1("# `secondmate` Guide\n\nHello world", "Fallback"), {
    title: "secondmate Guide",
    bodyMarkdown: "Hello world",
  });
  assert.deepEqual(splitLeadingH1("## Subheading only\n\nBody", "Fallback Title"), {
    title: "Fallback Title",
    bodyMarkdown: "## Subheading only\n\nBody",
  });
});

test("package.json and globals.css enforce zero-GSAP and Emil Kowalski CSS invariants", () => {
  const pkgRaw = fs.readFileSync(path.join(WEBSITE_ROOT, "package.json"), "utf8");
  const pkg = JSON.parse(pkgRaw) as {
    scripts?: Record<string, string>;
    dependencies?: Record<string, string>;
    devDependencies?: Record<string, string>;
  };

  assert.ok(pkg.scripts?.test, "package.json must define a test script");
  assert.equal(pkg.dependencies?.gsap, undefined);
  assert.equal(pkg.dependencies?.["@gsap/react"], undefined);
  assert.equal(pkg.devDependencies?.gsap, undefined);
  assert.equal(pkg.devDependencies?.["@gsap/react"], undefined);

  const cssRaw = fs.readFileSync(path.join(WEBSITE_ROOT, "app", "globals.css"), "utf8");
  const css = cssRaw.replace(/\/\*[\s\S]*?\*\//g, "");

  assert.equal((css.match(/transition\s*:[^;{}]*\ball\b/gi) ?? []).length, 0);
  assert.equal((css.match(/scale\(\s*0(?:\.0+)?\s*\)/gi) ?? []).length, 0);
  assert.equal((css.match(/\bease-in\b(?!-out)/gi) ?? []).length, 0);
  assert.ok(
    /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)/.test(css),
    "globals.css must include @media (prefers-reduced-motion: reduce)",
  );

  // Verify .film-modal-backdrop defaults to pointer-events: none so exit transitions never block clicks
  const backdropMatch = /\.film-modal-backdrop\s*\{([^}]+)\}/.exec(css);
  assert.ok(backdropMatch, ".film-modal-backdrop rule must exist");
  assert.match(backdropMatch[1], /pointer-events\s*:\s*none/);

  // Verify 100% of :hover selectors live inside @media (hover: hover) and (pointer: fine)
  const blockStack: string[] = [];
  let buf = "";
  const ungatedHovers: string[] = [];
  for (let i = 0; i < css.length; i++) {
    const ch = css[i];
    if (ch === "{") {
      const header = buf.trim();
      buf = "";
      blockStack.push(header);
      if (header.includes(":hover")) {
        const gated = blockStack.some(
          (b) =>
            b.includes("@media") &&
            b.includes("hover: hover") &&
            b.includes("pointer: fine"),
        );
        if (!gated) ungatedHovers.push(header);
      }
    } else if (ch === "}") {
      buf = "";
      blockStack.pop();
    } else {
      buf += ch;
    }
  }
  assert.deepEqual(ungatedHovers, []);
});
