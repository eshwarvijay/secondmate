import type { Metadata } from "next";
import { DocsPageShell } from "@/components/DocsPageShell";
import { renderMarkdown } from "@/lib/markdown";
import { getReferenceDoc } from "@/lib/parse";
import { getPluginMeta } from "@/lib/repo";

export const metadata: Metadata = {
  title: "Technical Reference",
  description:
    "Complete CLI, slash-command, specialist lens, tier model, SM_* environment variable, and GitHub Actions reference for secondmate.",
};

const plugin = getPluginMeta();
const doc = getReferenceDoc();
const { html, toc } = await renderMarkdown(doc.bodyMarkdown);

export default function ReferencePage() {
  return (
    <DocsPageShell
      kicker="Reference"
      title={doc.title}
      subtitle="Authoritative catalog of slash commands, skills, hooks, bin/* CLI tools, specialist review lenses, tier model rules, and SM_* configuration."
      version={plugin.version}
      toc={toc}
      html={html}
    />
  );
}
