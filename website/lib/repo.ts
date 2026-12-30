import fs from "node:fs";
import path from "node:path";

/**
 * Deterministic, offline-safe build-time access to the secondmate repository.
 *
 * Every version string, script count, telemetry series, and documentation route
 * is read strictly from local files in the repository root during `next build`.
 * Zero external network calls (`fetch`) ever fire at build time.
 */

function resolveRepoRoot(): string {
  const cwd = process.cwd();
  if (fs.existsSync(path.join(cwd, ".claude-plugin", "plugin.json"))) {
    return cwd;
  }
  return path.resolve(cwd, "..");
}

const REPO_ROOT = resolveRepoRoot();

export function repoPath(...segments: string[]): string {
  return path.join(REPO_ROOT, ...segments);
}

export function readRepoFile(...segments: string[]): string {
  const file = repoPath(...segments);
  try {
    return fs.readFileSync(file, "utf8");
  } catch (err) {
    throw new Error(
      `website: required repo file is missing: ${path.relative(REPO_ROOT, file)} (${String(err)})`,
    );
  }
}

export function listRepoDir(...segments: string[]): fs.Dirent[] {
  const dir = repoPath(...segments);
  try {
    return fs.readdirSync(dir, { withFileTypes: true });
  } catch (err) {
    throw new Error(
      `website: required repo directory is missing: ${path.relative(REPO_ROOT, dir)} (${String(err)})`,
    );
  }
}

export interface PluginMeta {
  name: string;
  version: string;
  description: string;
  homepage: string;
}

export function getPluginMeta(): PluginMeta {
  const raw = readRepoFile(".claude-plugin", "plugin.json");
  const parsed = JSON.parse(raw) as Partial<PluginMeta>;
  for (const key of ["name", "version", "description", "homepage"] as const) {
    if (!parsed[key] || typeof parsed[key] !== "string") {
      throw new Error(`website: .claude-plugin/plugin.json is missing "${key}"`);
    }
  }
  return parsed as PluginMeta;
}

/**
 * Persistent cumulative clone/install count tracked by `.github/badge-clones.json`.
 */
export function getCloneCount(): number {
  const raw = readRepoFile(".github", "badge-clones.json");
  const parsed = JSON.parse(raw) as { message?: unknown };
  const n = Number(parsed.message);
  if (!Number.isFinite(n) || n < 0) {
    throw new Error(`website: .github/badge-clones.json has invalid count: ${String(parsed.message)}`);
  }
  return n;
}

export interface CloneDataPoint {
  date: string;
  daily: number;
  cumulative: number;
}

export interface CloneTelemetry {
  totalInstalls: number;
  peakDaily: number;
  points: CloneDataPoint[];
}

/**
 * Daily and cumulative install series built from `.github/clone-history.json`
 * and anchored to `.github/badge-clones.json`.
 */
export function getCloneTelemetry(): CloneTelemetry {
  const totalInstalls = getCloneCount();
  const raw = readRepoFile(".github", "clone-history.json");
  const parsed = JSON.parse(raw) as Record<string, unknown>;
  const dates = Object.keys(parsed).sort();
  if (dates.length === 0) {
    throw new Error("website: .github/clone-history.json contains zero data points");
  }

  const dailyEntries = dates.map((date) => {
    const v = Number(parsed[date]);
    if (!Number.isFinite(v) || v < 0) {
      throw new Error(`website: invalid clone count for ${date}`);
    }
    return { date, daily: v };
  });

  const sumDaily = dailyEntries.reduce((acc, item) => acc + item.daily, 0);
  let running = Math.max(0, totalInstalls - sumDaily);
  let peakDaily = 0;

  const points: CloneDataPoint[] = dailyEntries.map(({ date, daily }) => {
    running += daily;
    if (daily > peakDaily) peakDaily = daily;
    return {
      date,
      daily,
      cumulative: running,
    };
  });

  return {
    totalInstalls: Math.max(totalInstalls, running),
    peakDaily,
    points,
  };
}

const SCRIPT_EXTENSIONS = new Set([".sh", ".py", ".ts"]);

export function getBinScriptCount(): number {
  const entries = listRepoDir("bin");
  const count = entries.filter(
    (e) => e.isFile() && SCRIPT_EXTENSIONS.has(path.extname(e.name)),
  ).length;
  if (count < 10) {
    throw new Error(`website: expected bin/ scripts, found ${count}`);
  }
  return count;
}

/** Fail fast when a parser expected a marker that no longer exists in a source doc. */
export function requireMarker(haystack: string, marker: string, where: string): number {
  const idx = haystack.indexOf(marker);
  if (idx === -1) {
    throw new Error(
      `website: could not find marker ${JSON.stringify(marker)} in ${where}. ` +
        `The source doc changed shape — update website/lib/parse.ts to match.`,
    );
  }
  return idx;
}
