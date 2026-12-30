import type { Metadata } from "next";
import { DocsPageShell } from "@/components/DocsPageShell";
import { renderMarkdown } from "@/lib/markdown";
import { getArchitectureDoc } from "@/lib/parse";
import { getPluginMeta } from "@/lib/repo";

export const metadata: Metadata = {
  title: "Architecture",
  description:
    "How secondmate turns a single coding agent into an isolated, cross-model maker/checker control plane.",
};

const plugin = getPluginMeta();
const doc = getArchitectureDoc();
const { html, toc } = await renderMarkdown(doc.bodyMarkdown);

export default function ArchitecturePage() {
  return (
    <DocsPageShell
      kicker="Architecture"
      title={doc.title}
      subtitle="Design invariants, stage-by-stage state machines, scope-guard boundaries, and opt-in multi-clone team mode."
      version={plugin.version}
      toc={toc}
      html={html}
    />
  );
}
