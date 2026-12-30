export function cn(...inputs: (string | undefined | null | false)[]): string {
  return inputs.filter(Boolean).join(" ");
}

/**
 * Prefix public asset paths (`/videos/...`, `/diagrams/...`, `/secondmate.svg`)
 * with `NEXT_PUBLIC_BASE_PATH` so static exports work both at `/` locally and
 * under `/<repo>` on GitHub Pages.
 *
 * Never wrap Next `<Link href="/...">` with `assetPath` — Next.js prepends
 * `basePath` to `<Link>` automatically.
 */
export function assetPath(relPath: string): string {
  const base = (process.env.NEXT_PUBLIC_BASE_PATH ?? "").replace(/\/+$/, "");
  const normalized = relPath.startsWith("/") ? relPath : `/${relPath}`;
  if (!base) return normalized;
  if (normalized === base || normalized.startsWith(`${base}/`)) {
    return normalized;
  }
  return `${base}${normalized}`;
}
