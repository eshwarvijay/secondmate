/**
 * scope-guard-extension.ts -- pi extension for confining maker sessions to their own git worktree
 *
 * This extension provides scope confinement for pi maker sessions, equivalent to the Claude Code
 * PreToolUse hook behavior in bin/scope-guard.py. It denies:
 *   - Bash/Read/Edit/Write calls that escape the worktree boundary
 *   - Credential-store commands (macOS Keychain via `security`, `gh auth`) unless SM_MAKER_ALLOW_CREDS=1
 *   - Common Bash evasion patterns (var expansion, command substitution, interpreter inline code, pipelines into shells)
 *
 * ACTIVATION: only when the session's cwd is inside a git worktree marked by mark-maker.sh.
 * The marker lives OUTSIDE the worktree tree entirely (keyed by a hash of the worktree's realpath),
 * so this extension's own path-confinement prevents the marked session from writing/deleting it.
 *
 * FAIL-OPEN vs FAIL-CLOSED:
 *   - Can we tell if this is a maker session (no marker, git unavailable, cwd gone)? -> Fail OPEN (allow)
 *   - Given a CONFIRMED maker session, is a specific path/command in or out of scope? -> Fail CLOSED (deny)
 *   - ANY exception during decision? -> Fail CLOSED (deny) to prevent silent bypass
 *
 * LIMITATIONS (by design, same as scope-guard.py):
 *   - String-heuristic Bash checks cannot enumerate every possible command encoding (Turing-complete-adjacent)
 *   - TOCTOU: path check happens before actual file operation, nothing prevents symlink swap
 *   - Does NOT catch: direct redirections (`cat</etc/passwd`), deferred execution (`find -exec` with path),
 *     interpreter exec() calls (`os.system()` inside python -c), or truly adversarial command encoding
 *
 *   Shell whitespace variations: The tokenization heuristic only splits on plain spaces; tabs/other whitespace
 *   characters are not guaranteed to be caught as word separators. This is a documented, accepted limitation.
 *
 * DOCUMENTATION: This is a best-effort deterrent, not a sandbox. See bin/scope-guard.py for full details.
 */

import { execFileSync as _nodeExecFileSync } from "child_process";
import * as _nodeFs from "fs";
import * as _nodePath from "path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const _SHELL_INTERPRETERS = ["sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh"];
const _INTERPRETER_CODE_FLAG: Record<string, string> = {
  python: "-c", python3: "-c", python2: "-c",
  node: "-e", nodejs: "-e",
  ruby: "-e",
  perl: "-e",
  php: "-r",
};
const _SHELL_C_WRAPPERS = ["sh", "bash", "zsh", "env"];
const _MAX_NESTED_DEPTH = 4;
const _EMBEDDED_PATH_RE = /~?\/[^\s'"()]+|~[^\s'"()]*/g;

// Resolve symlinks like Python's os.path.realpath: follow symlinks through existing path
// components, and for non-existent components, pass them through unresolved.
function resolveSymlinks(filepath: string, baseDir: string): string {
  const resolved = require("path").resolve(baseDir, filepath);
  const parts = resolved.split(require("path").sep).filter(p => p);

  if (parts.length === 0) {
    return resolved.startsWith(require("path").sep) ? resolved : "/";
  }

  // Start with the root
  const sep = require("path").sep;
  let current = resolved.startsWith(sep) ? sep : "/";

  for (const part of parts) {
    const candidate = require("path").join(current, part);

    try {
      // Use lstat to check if it's a symlink without following it
      const stat = require("fs").lstatSync(candidate);

      if (stat.isSymbolicLink()) {
        // Resolve the symlink target
        const target = require("fs").readlinkSync(candidate);
        const resolvedTarget = require("path").isAbsolute(target) ? target : require("path").join(current, target);

        // Now we need to continue with the resolved target + remaining parts
        const remainingParts = parts.slice(parts.indexOf(part) + 1);
        if (remainingParts.length > 0) {
          const remainingPath = require("path").join(...remainingParts);
          const fullPath = require("path").join(resolvedTarget, remainingPath);
          // Recursively resolve the full path
          return resolveSymlinks(fullPath, "/");
        } else {
          return resolvedTarget;
        }
      } else {
        // Not a symlink, just continue
        current = candidate;
      }
    } catch (e) {
      // Component doesn't exist yet, or some other error
      // Just continue building the path (this handles new files that don't exist yet)
      current = require("path").join(current, part);
    }
  }

  return current;
}

function _marker_root(): string {
  return process.env.SM_MARKER_ROOT || `${process.env.HOME || process.env.USERPROFILE}/.secondmate-markers`;
}

function _marker_path_for(root: string): string {
  const crypto = require("crypto");
  const key = crypto.createHash("sha256").update(root).digest("hex");
  return `${_marker_root()}/${key}.marker`;
}

function _is_path_candidate(tok: string): boolean {
  // Only treat as path candidate if it looks like a path (not flags, subcommands, etc.)
  // This prevents crashes on commands like 'ls -la', 'git status', 'mkdir newdir'
  // Must contain a path separator or be a relative filename (not starting with -)
  if (tok.startsWith("/") || tok.startsWith("~") || tok.includes("$HOME")) return true;
  if (tok.includes("$")) return true;
  if (tok.includes("$(") || tok.includes("`")) return true;
  if (tok.split("/").includes("..")) return true;
  // Also catch tokens that contain a path separator (relative paths like 'src/file.ts')
  if (tok.includes("/")) return true;
  // Relative filenames without path separator: these could be valid paths
  // But NOT flags (starting with -) or multi-word tokens
  if (!tok.startsWith("-") && tok.length > 0) return true;
  return false;
}

function _has_unresolvable_ref(tok: string): boolean {
  if (tok.includes("$(") || tok.includes("`")) return true;
  const matches = tok.match(/\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?/g);
  if (matches) {
    for (const m of matches) {
      if (m.replace(/\$\{?|\}?/g, "") !== "HOME") return true;
    }
  }
  return false;
}

function _resolve_token(tok: string, cwd: string): string {
  let t = tok;
  if (t.startsWith("~")) {
    t = require("os").homedir() + t.slice(1);
  }
  if (t.includes("$HOME")) {
    t = t.replace("$HOME", process.env.HOME || process.env.USERPROFILE || require("os").homedir());
  }
  if (!t.startsWith("/")) {
    t = `${cwd}/${t}`;
  }
  // Use resolveSymlinks to handle symlinks and non-existent paths like Python's os.path.realpath(p)
  return resolveSymlinks(t, "/");
}

function _within_root(path: string, root: string): boolean {
  // Resolve both paths to their real values (follows symlinks like macOS /tmp -> /private/tmp)
  // Use resolveSymlinks-like logic to handle non-existent paths gracefully
  try {
    const realPath = require("fs").realpathSync(path);
    const realRoot = require("fs").realpathSync(root);
    return realPath === realRoot || realPath.startsWith(realRoot + require("path").sep);
  } catch {
    // If realpath fails (e.g., path doesn't exist), fall back to simpler comparison
    return path === root || path.startsWith(root + require("path").sep);
  }
}

function _is_path_violation(pathValue: string | undefined, cwd: string, root: string): { allowed: boolean; reason: string } {
  if (!pathValue) return { allowed: false, reason: "missing path" };
  // Resolve relative paths against cwd (worktree root), then follow symlinks with resolveSymlinks
  // Matching scope-guard.py's: p = os.path.join(cwd, p); resolved = os.path.realpath(p)
  let resolved = resolveSymlinks(pathValue as string, cwd);
  if (_within_root(resolved, root)) return { allowed: true, reason: "" };
  return { allowed: false, reason: `'${pathValue}' resolves to ${resolved}, outside the maker's worktree (${root})` };
}

function _credential_command(tokens: string[]): string | null {
  for (let i = 0; i < tokens.length; i++) {
    if (tokens[i] === "security") return "'security' reads the macOS Keychain";
    if (tokens[i] === "gh" && i + 1 < tokens.length && tokens[i + 1] === "auth") return "'gh auth' reads stored GitHub credentials";
  }
  return null;
}

function _embedded_code_violation(code: string | undefined, cwd: string, root: string): string | null {
  if (!code) return null;
  // Create a fresh regex instance each call to avoid lastIndex state bleeding across calls
  const pattern = new RegExp(_EMBEDDED_PATH_RE.source, _EMBEDDED_PATH_RE.flags);
  let match;
  while ((match = pattern.exec(code)) !== null) {
    const tok = match[0];
    if (_has_unresolvable_ref(tok)) {
      return `ambiguous path-like token '${tok}' embedded in interpreter code (unresolved shell variable/substitution)`;
    }
    const resolved = _resolve_token(tok, cwd);
    if (!_within_root(resolved, root)) {
      return `embedded interpreter code references '${tok}' -> resolves to ${resolved}, outside the maker's worktree (${root})`;
    }
  }
  return null;
}

function _interpreter_inline_code_violation(tokens: string[], cwd: string, root: string): string | null {
  for (let i = 0; i < tokens.length; i++) {
    const flag = _INTERPRETER_CODE_FLAG[require("path").basename(tokens[i])];
    if (!flag) continue;
    for (let j = i + 1; j < tokens.length; j++) {
      if (tokens[j] === flag && j + 1 < tokens.length) {
        const reason = _embedded_code_violation(tokens[j + 1], cwd, root);
        if (reason) return reason;
        break;
      }
    }
  }
  return null;
}

function _pipeline_into_shell(tokens: string[]): string | null {
  const segments: string[][] = [];
  let current: string[] = [];
  for (const tok of tokens) {
    if (tok === "|") {
      segments.push(current);
      current = [];
    } else {
      current.push(tok);
    }
  }
  segments.push(current);
  if (segments.length < 2) return null;
  const last = segments[segments.length - 1];
  if (last.length > 0 && _SHELL_INTERPRETERS.includes(require("path").basename(last[0]))) {
    return `pipeline's final stage is a shell interpreter ('${require("path").basename(last[0])}') -- denied by default (what a piped-in script will do can't be verified without executing it)`;
  }
  return null;
}

function _nested_command_violation(tokens: string[], cwd: string, root: string, depth: number): string | null {
  if (depth >= _MAX_NESTED_DEPTH) return null;
  for (let i = 0; i < tokens.length; i++) {
    const name = require("path").basename(tokens[i]);
    let nested_code: string | undefined, label: string | undefined;
    if (_SHELL_C_WRAPPERS.includes(name)) {
      for (let j = i + 1; j < tokens.length; j++) {
        if (tokens[j] === "-c" && j + 1 < tokens.length) {
          nested_code = tokens[j + 1];
          label = `${name} -c`;
          break;
        }
      }
    } else if (name === "eval" && i + 1 < tokens.length) {
      nested_code = tokens.slice(i + 1).join(" ");
      label = "eval";
    }
    if (nested_code === undefined) continue;
    const { allowed, reason } = check_bash(nested_code, cwd, root, depth + 1);
    if (!allowed) return `${reason} (nested in ${label})`;
  }
  return null;
}

function check_bash(command: string | undefined, cwd: string, root: string, _depth = 0): { allowed: boolean; reason: string } {
  let tokens: string[];
  try {
    // Simple whitespace split for shell command tokens
    const parts = (command || "").trim();
    if (!parts) {
      tokens = [];
    } else {
      // Basic shell tokenization - split on whitespace, preserving quoted strings
      tokens = [];
      let current = "";
      let inQuote = false;
      let quoteChar = "";
      
      for (let i = 0; i < parts.length; i++) {
        const char = parts[i];
        if ((char === '"' || char === "'") && !inQuote) {
          inQuote = true;
          quoteChar = char;
        } else if (char === quoteChar && inQuote) {
          inQuote = false;
          quoteChar = "";
        } else if (char === " " && !inQuote) {
          if (current.length > 0) {
            tokens.push(current);
            current = "";
          }
        } else {
          current += char;
        }
      }
      if (current.length > 0) {
        tokens.push(current);
      }
      // Check for unbalanced quotes - tokenizer ended while still inside a quote
      if (inQuote) {
        return { allowed: false, reason: "unparseable shell syntax -- ambiguous, denying" };
      }
    }
  } catch {
    return { allowed: false, reason: "unparseable shell syntax -- ambiguous, denying" };
  }

  if (process.env.SM_MAKER_ALLOW_CREDS !== "1") {
    const cred = _credential_command(tokens);
    if (cred) return { allowed: false, reason: `blocked: ${cred} (set SM_MAKER_ALLOW_CREDS=1 to allow)` };
  }

  const pipeline_reason = _pipeline_into_shell(tokens);
  if (pipeline_reason) return { allowed: false, reason: pipeline_reason };

  const interp_reason = _interpreter_inline_code_violation(tokens, cwd, root);
  if (interp_reason) return { allowed: false, reason: interp_reason };

  for (const tok of tokens) {
    if (!_is_path_candidate(tok)) continue;
    if (_has_unresolvable_ref(tok)) {
      return { allowed: false, reason: `ambiguous path token '${tok}' (unresolved shell variable/substitution)` };
    }
    const resolved = _resolve_token(tok, cwd);
    if (!_within_root(resolved, root)) {
      return { allowed: false, reason: `'${tok}' resolves to ${resolved}, outside the maker's worktree (${root})` };
    }
  }

  const nested_reason = _nested_command_violation(tokens, cwd, root, _depth);
  if (nested_reason) return { allowed: false, reason: nested_reason };

  return { allowed: true, reason: "" };
}

const _SUBAGENT_TOOLS = new Set([
  "task",
  "agent",
  "dispatch_agent",
  "spawn_agent",
  "invoke_subagent",
  "swarm",
  "define_subagent",
]);

const _SUPERVISOR_ONLY_SCRIPTS = [
  "spawn-sub-sup.sh",
  "merge-sequencer.sh",
  "plan-committee.sh",
  "verify-gate.sh",
  "close-out.sh",
  "launch-checker.sh",
];

const _READONLY_BASH_MUTATION_RE =
  /(?:^|[;&|]\s*)(?:rm|mv|cp|chmod|chown|truncate|tee|git\s+(?:commit|merge|push|reset|checkout|clean|rebase|cherry-pick|am|apply))\b/;

function _frozen_sha_for_cwd(cwd: string): string {
  try {
    const br = _nodeExecFileSync("git", ["-C", cwd, "symbolic-ref", "-q", "--short", "HEAD"], {
      encoding: "utf-8",
      timeout: 3000,
    }).trim();
    if (!br.startsWith("sm/")) return "";
    const taskId = br.slice(3);
    if (!/^[A-Za-z0-9_-]{1,128}$/.test(taskId)) return "";
    const overrideRoot = (process.env.SM_KERNEL_STATE_ROOT ?? "").trim();
    let sfile = "";
    if (overrideRoot && _nodePath.isAbsolute(overrideRoot)) {
      sfile = _nodePath.join(overrideRoot, taskId, "state.json");
    } else {
      const cdirRaw = _nodeExecFileSync("git", ["-C", cwd, "rev-parse", "--git-common-dir"], {
        encoding: "utf-8",
        timeout: 3000,
      }).trim();
      if (!cdirRaw) return "";
      const cdir = _nodePath.isAbsolute(cdirRaw) ? cdirRaw : _nodePath.resolve(cwd, cdirRaw);
      sfile = _nodePath.join(cdir, "secondmate-state", taskId, "state.json");
    }
    if (!_nodeFs.existsSync(sfile) || _nodeFs.lstatSync(sfile).isSymbolicLink()) return "";
    const doc = JSON.parse(_nodeFs.readFileSync(sfile, "utf-8"));
    return typeof doc?.frozen_sha === "string" ? doc.frozen_sha : "";
  } catch {
    return "";
  }
}

function _pre_worktree_fence(
  toolName: string,
  toolInput: Record<string, unknown>,
  cwd: string,
): { allowed: boolean; reason: string } {
  const lower = toolName.toLowerCase();
  const role = (process.env.SM_AGENT_ROLE ?? "").trim();
  if (role === "maker" || role === "checker" || role === "researcher") {
    if (_SUBAGENT_TOOLS.has(lower)) {
      return { allowed: false, reason: `SM_AGENT_ROLE=${role} cannot spawn subagents via '${toolName}'` };
    }
    if (lower === "bash") {
      const command = typeof toolInput?.["command"] === "string" ? (toolInput["command"] as string) : "";
      for (const sup of _SUPERVISOR_ONLY_SCRIPTS) {
        const escaped = sup.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        if (new RegExp(`(?:^|[\\s/"'])${escaped}(?:$|[\\s"'])`).test(command)) {
          return { allowed: false, reason: `SM_AGENT_ROLE=${role} cannot invoke supervisor-only script '${sup}'` };
        }
      }
      if ((role === "checker" || role === "researcher") && _READONLY_BASH_MUTATION_RE.test(command)) {
        return { allowed: false, reason: `read-only SM_AGENT_ROLE=${role} cannot execute mutating Bash command` };
      }
    }
    if ((role === "checker" || role === "researcher") && (lower === "write" || lower === "edit" || lower === "notebookedit")) {
      return { allowed: false, reason: `read-only SM_AGENT_ROLE=${role} cannot mutate files via '${toolName}'` };
    }
  }
  if ((lower === "write" || lower === "edit" || lower === "notebookedit" || lower === "bash") && role !== "supervisor") {
    const fsha = _frozen_sha_for_cwd(cwd);
    if (fsha) {
      return {
        allowed: false,
        reason: `review-freeze active at ${fsha.slice(0, 12)}: supervisor must run gate-kernel.py reopen before '${toolName}'`,
      };
    }
  }
  return { allowed: true, reason: "" };
}

function decide(
  toolName: string,
  toolInput: Record<string, unknown>,
  cwd: string,
  root: string,
): { allowed: boolean; reason: string } {
  const lower = toolName.toLowerCase();
  if (_SUBAGENT_TOOLS.has(lower)) {
    return { allowed: false, reason: `child/maker session cannot invoke subagent orchestration tool '${toolName}'` };
  }
  const pre = _pre_worktree_fence(toolName, toolInput, cwd);
  if (!pre.allowed) return pre;

  // Use lowercase tool names (what pi actually emits)
  if (lower === "bash") {
    const command = (toolInput["command"] as string | undefined) ?? "";
    for (const sup of _SUPERVISOR_ONLY_SCRIPTS) {
      const escaped = sup.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      if (new RegExp(`(?:^|[\\s/"'])${escaped}(?:$|[\\s"'])`).test(command)) {
        return { allowed: false, reason: `maker/child session cannot invoke supervisor-only script '${sup}'` };
      }
    }
    return check_bash(command, cwd, root);
  }

  // Use 'path' (not 'file_path' or 'notebook_path') - what pi's built-in tools actually use
  if (lower === "read" || lower === "write" || lower === "edit" || lower === "notebookedit") {
    const pathValue = (toolInput["path"] as string | undefined);
    return _is_path_violation(pathValue, cwd, root);
  }

  // Tool outside this extension's scope
  return { allowed: true, reason: "" };
}

function is_maker_worktree(cwd: string): string | null {
  try {
    const { execFileSync } = require("child_process");
    // Use argv array instead of shell string to avoid shell metacharacter interpretation
    // (e.g., quotes in cwd causing parse errors, leading to fail-OPEN security bypass)
    const top = execFileSync("git", ["-C", cwd, "rev-parse", "--show-toplevel"], {
      encoding: "utf-8",
      timeout: 3000,
    }).trim();
    if (!top) return null;
    const root = require("path").resolve(top);

    const marker_path = _marker_path_for(root);
    if (!require("fs").existsSync(marker_path)) return null;

    // Defensive: marker must be outside worktree
    if (_within_root(require("path").resolve(marker_path), root)) return null;

    return root;
  } catch {
    return null;
  }
}

export default function (pi: ExtensionAPI) {
  pi.on("tool_call", async (event, ctx) => {
    const cwd = ctx.cwd;
    const pre = _pre_worktree_fence(event.toolName, (event.input ?? {}) as Record<string, unknown>, cwd);
    if (!pre.allowed) {
      if (ctx.hasUI) {
        ctx.ui.notify(`Scope guard: ${pre.reason}`, "warning");
      }
      return { block: true, reason: pre.reason };
    }

    // Only enforce worktree path confinement in marked maker sessions
    const root = is_maker_worktree(cwd);
    if (!root) return undefined;

    const lowerName = event.toolName.toLowerCase();
    if (!_SUBAGENT_TOOLS.has(lowerName) && !["bash", "read", "write", "edit", "notebookedit"].includes(lowerName)) {
      return undefined;
    }
    let allowed: boolean, reason: string;
    try {
      ({ allowed, reason } = decide(event.toolName, event.input, cwd, root));
    } catch (e) {
      // FAIL-CLOSED: ANY exception during decision means we deny by default
      // This prevents any bug in the decision logic from silently bypassing confinement
      allowed = false;
      reason = `decision error (internal exception) -- blocked by fail-closed policy`;
    }

    if (!allowed) {
      if (ctx.hasUI) {
        ctx.ui.notify(`Scope guard: ${reason}`, "warning");
      }
      return { block: true, reason };
    }

    return undefined;
  });

  // Register a helper command to check marker status
  pi.registerCommand("scope-guard-status", {
    description: "Check scope guard marker status for current worktree",
    handler: async (_args, ctx) => {
      const root = is_maker_worktree(ctx.cwd);
      const isMarkerSet = root !== null;
      
      let msg = `Current worktree: ${ctx.cwd}\n`;
      msg += `Scope guard: ${isMarkerSet ? "ACTIVE" : "INACTIVE (worktree not marked)"}\n`;
      
      if (root) {
        msg += `Marker path: ${_marker_path_for(root)}\n`;
      }
      
      ctx.ui.notify(msg, "info");
    },
  });
}
