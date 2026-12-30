import Link from "next/link";
import { DocsToc } from "@/components/DocsToc";
import type { TocEntry } from "@/lib/markdown";

export function DocsPageShell({
  kicker,
  title,
  subtitle,
  version,
  toc,
  html,
}: {
  kicker: string;
  title: string;
  subtitle: string;
  version: string;
  toc: TocEntry[];
  html: string;
}) {
  return (
    <div className="container docs-page">
      <header className="docs-page-header">
        <div className="docs-breadcrumb">
          <Link href="/">secondmate</Link>
          <span aria-hidden="true">/</span>
          <span>{kicker}</span>
          <span className="docs-version-pill tabular">v{version}</span>
        </div>
        <h1 className="docs-page-title">{title}</h1>
        <p className="docs-page-subtitle">{subtitle}</p>
      </header>

      {toc.length > 0 ? (
        <details className="docs-mobile-toc">
          <summary>On this page ({toc.length})</summary>
          <nav aria-label="Mobile table of contents">
            <ul>
              {toc.map((entry) => (
                <li key={entry.slug} className={entry.depth === 3 ? "toc-depth-3" : undefined}>
                  <a href={`#${entry.slug}`}>{entry.text}</a>
                </li>
              ))}
            </ul>
          </nav>
        </details>
      ) : null}

      <div className="docs-layout">
        <aside className="docs-sidebar">
          <DocsToc entries={toc} />
        </aside>
        <article className="prose" dangerouslySetInnerHTML={{ __html: html }} />
      </div>
    </div>
  );
}
