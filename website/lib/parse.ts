import { readRepoFile } from "./repo";

/**
 * Build-time documentation loaders reading straight from canonical repo markdown:
 * - docs/REFERENCE.md   -> /reference/
 * - docs/ARCHITECTURE.md -> /architecture/
 * - CHANGELOG.md        -> /changelog/
 *
 * Strips only the leading `# H1` title line when rendered inside a dedicated
 * documentation page header so pages never emit duplicate `<h1>` elements.
 */

export interface RepoDoc {
  title: string;
  bodyMarkdown: string;
}

export function splitLeadingH1(md: string, fallbackTitle: string): RepoDoc {
  const trimmed = md.trimStart();
  const match = /^#\s+([^\n]+)\n+/.exec(trimmed);
  if (!match) {
    return { title: fallbackTitle, bodyMarkdown: trimmed };
  }
  return {
    title: match[1].replace(/`/g, "").trim(),
    bodyMarkdown: trimmed.slice(match[0].length),
  };
}

export function getReferenceDoc(): RepoDoc {
  const md = readRepoFile("docs", "REFERENCE.md");
  return splitLeadingH1(md, "Technical Reference");
}

export function getArchitectureDoc(): RepoDoc {
  const md = readRepoFile("docs", "ARCHITECTURE.md");
  return splitLeadingH1(md, "Architecture");
}

export function getChangelogDoc(): RepoDoc {
  const md = readRepoFile("CHANGELOG.md");
  return splitLeadingH1(md, "Changelog");
}

export function isMitLicensed(): boolean {
  const readme = readRepoFile("README.md");
  return /MIT/i.test(readme);
}
