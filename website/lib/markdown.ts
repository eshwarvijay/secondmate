import MarkdownIt from "markdown-it";
import { renderMermaidToSvg } from "./mermaid-ssr";

/**
 * Build-time markdown renderer for `/reference/`, `/architecture/`, and `/changelog/`.
 * - Generates GitHub-compatible heading slugs (handling apostrophes, `&`, and duplicates)
 *   and collects H2/H3 entries for desktop + mobile Tables of Contents.
 * - Replaces ```mermaid fences with build-time SSR inline SVGs.
 * - Wraps tables in `.table-wrap` and code blocks in `.codeblock` so narrow `320px`
 *   viewports scroll cleanly inside the block with zero page-level overflow.
 * - Rewrites repo-relative links (`README.md`, `docs/REFERENCE.md`,
 *   `docs/ARCHITECTURE.md`, `CHANGELOG.md`) cleanly with `NEXT_PUBLIC_BASE_PATH`
 *   and neutralizes non-http(s)/mailto schemes (`javascript:`, `data:`, `vbscript:`).
 */

export interface TocEntry {
  depth: number;
  text: string;
  slug: string;
}

function getBasePath(): string {
  return (process.env.NEXT_PUBLIC_BASE_PATH ?? "").replace(/\/+$/, "");
}

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export function slugify(text: string): string {
  return text
    .toLowerCase()
    .replace(/<[^>]+>/g, "")
    .replace(/[`*_'’]/g, "")
    .replace(/[^\p{L}\p{N}\s-]/gu, "")
    .trim()
    .replace(/ /g, "-");
}

function splitHrefAndHash(raw: string): { pathPart: string; hashPart: string } {
  const hashIdx = raw.indexOf("#");
  if (hashIdx === -1) return { pathPart: raw, hashPart: "" };
  return { pathPart: raw.slice(0, hashIdx), hashPart: raw.slice(hashIdx) };
}

export function rewriteHref(
  rawHref: string,
  basePathOverride?: string,
): { href: string; external: boolean } {
  const trimmed = rawHref.trim();
  if (!trimmed) return { href: "#", external: false };
  if (trimmed.startsWith("#")) return { href: trimmed, external: false };

  // Explicit URI scheme check: allow only http(s) and mailto; neutralize executable schemes.
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(trimmed) || trimmed.startsWith("//")) {
    if (/^https?:\/\//i.test(trimmed)) return { href: trimmed, external: true };
    if (/^mailto:/i.test(trimmed)) return { href: trimmed, external: false };
    return { href: "#", external: false };
  }

  const basePath =
    basePathOverride !== undefined
      ? basePathOverride.replace(/\/+$/, "")
      : getBasePath();

  const { pathPart, hashPart } = splitHrefAndHash(trimmed);
  const clean = pathPart.replace(/^\.\//, "");

  if (clean === "README.md" || clean === "../README.md") {
    return { href: `${basePath}/${hashPart}`, external: false };
  }
  if (
    clean === "docs/REFERENCE.md" ||
    clean === "REFERENCE.md" ||
    clean === "../docs/REFERENCE.md"
  ) {
    return { href: `${basePath}/reference/${hashPart}`, external: false };
  }
  if (
    clean === "docs/ARCHITECTURE.md" ||
    clean === "ARCHITECTURE.md" ||
    clean === "../docs/ARCHITECTURE.md"
  ) {
    return { href: `${basePath}/architecture/${hashPart}`, external: false };
  }
  if (clean === "CHANGELOG.md" || clean === "../CHANGELOG.md") {
    return { href: `${basePath}/changelog/${hashPart}`, external: false };
  }

  const ghPath = clean.replace(/^(?:\.\.\/)+/, "");
  return {
    href: `https://github.com/eshwarvijay/secondmate/blob/main/${ghPath}${hashPart}`,
    external: true,
  };
}

export function createMd(collectToc = false): {
  md: MarkdownIt;
  toc: TocEntry[];
  mermaidBlocks: string[];
} {
  const toc: TocEntry[] = [];
  const mermaidBlocks: string[] = [];
  const slugCounts = new Map<string, number>();

  const md = new MarkdownIt({
    html: false,
    linkify: true,
    typographer: false,
  });

  // Strict link scheme allowlist (blocks data:image/svg+xml, javascript:, vbscript:, file:).
  md.validateLink = (url: string): boolean => {
    const u = url.trim();
    if (!u) return false;
    if (u.startsWith("#")) return true;
    if (u.startsWith("//")) return false;
    if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(u)) {
      return /^https?:\/\//i.test(u) || /^mailto:/i.test(u);
    }
    return true;
  };

  md.renderer.rules.heading_open = (tokens, idx) => {
    const inline = tokens[idx + 1];
    const rawContent = inline?.content ?? "";
    const text = rawContent.replace(/[`*_]/g, "").trim();
    const baseSlug = slugify(rawContent) || "section";
    const seen = slugCounts.get(baseSlug) ?? 0;
    slugCounts.set(baseSlug, seen + 1);
    const slug = seen === 0 ? baseSlug : `${baseSlug}-${seen}`;
    const depth = Number(tokens[idx].tag.slice(1));

    if (collectToc && (depth === 2 || depth === 3)) {
      toc.push({ depth, text, slug });
    }
    return `<h${depth} id="${escapeHtml(slug)}">`;
  };

  md.renderer.rules.fence = (tokens, idx) => {
    const token = tokens[idx];
    const lang = token.info.trim().split(/\s+/)[0] ?? "";
    if (lang === "mermaid") {
      const blockIdx = mermaidBlocks.push(token.content) - 1;
      return `<div class="mermaid"><!--mermaid-block-${blockIdx}--></div>`;
    }
    return (
      `<div class="codeblock"${lang ? ` data-lang="${escapeHtml(lang)}"` : ""}>` +
      `<pre><code>${escapeHtml(token.content)}</code></pre></div>`
    );
  };

  md.renderer.rules.table_open = () => `<div class="table-wrap"><table>`;
  md.renderer.rules.table_close = () => `</table></div>`;

  const defaultLinkOpen =
    md.renderer.rules.link_open ??
    ((tokens, idx, options, _env, self) => self.renderToken(tokens, idx, options));

  md.renderer.rules.link_open = (tokens, idx, options, env, self) => {
    const hrefIdx = tokens[idx].attrIndex("href");
    if (hrefIdx >= 0) {
      const original = tokens[idx].attrs![hrefIdx][1];
      const { href, external } = rewriteHref(original);
      tokens[idx].attrs![hrefIdx][1] = href;
      if (external) {
        tokens[idx].attrSet("target", "_blank");
        tokens[idx].attrSet("rel", "noopener noreferrer");
      }
    }
    return defaultLinkOpen(tokens, idx, options, env, self);
  };

  return { md, toc, mermaidBlocks };
}

let mermaidSeq = 0;

export async function renderMarkdown(
  source: string,
): Promise<{ html: string; toc: TocEntry[] }> {
  const { md, toc, mermaidBlocks } = createMd(true);
  let html = md.render(source);
  for (const [i, blockSource] of mermaidBlocks.entries()) {
    const svg = await renderMermaidToSvg(`mermaid-diagram-${mermaidSeq++}`, blockSource);
    const fallback = `<pre class="mermaid-source"><code>${escapeHtml(blockSource)}</code></pre>`;
    html = html.replace(`<!--mermaid-block-${i}-->`, svg ?? fallback);
  }
  return { html, toc };
}

export function renderInline(source: string): string {
  const { md } = createMd(false);
  return md.renderInline(source);
}
