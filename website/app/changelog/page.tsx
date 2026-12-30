import type { Metadata } from "next";
import { DocsPageShell } from "@/components/DocsPageShell";
import { renderMarkdown } from "@/lib/markdown";
import { getChangelogDoc } from "@/lib/parse";
import { getPluginMeta } from "@/lib/repo";

export const metadata: Metadata = {
  title: "Changelog",
  description: "Release history and version notes for secondmate.",
};

const plugin = getPluginMeta();
const doc = getChangelogDoc();
const { html, toc } = await renderMarkdown(doc.bodyMarkdown);

export default function ChangelogPage() {
  return (
    <DocsPageShell
      kicker="Changelog"
      title={doc.title}
      subtitle="Version-by-version release notes across the supervisor control plane, specialist review lenses, Funes memory sync, and CLI tooling."
      version={plugin.version}
      toc={toc}
      html={html}
    />
  );
}
