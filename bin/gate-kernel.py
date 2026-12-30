#!/usr/bin/env python3
"""gate-kernel.py -- deterministic post-condition diff risk escalator, inherited-session reconciler,
child-session role fence, and post-LGTM review-freeze guard.

State lives strictly OUTSIDE any maker-writable worktree under:
  <git-common-dir>/secondmate-state/<task-id>/  (0700 dir, 0600 files, O_NOFOLLOW, flock-serialized)

Subcommands:
  gate-kernel.py verify-diff --worktree WT --base REF [--entry-preset P] [--task-id ID]
                             [--allow PATTERN]... [--raw-spec FILE] [--raw-spec-text TXT]
                             [--require-clean] [--json]
  gate-kernel.py verify-inherited --repo REPO --task-id ID [--worktree WT] [--json]
  gate-kernel.py check-role --require ROLE [--action NAME]
  gate-kernel.py freeze --repo REPO --task-id ID --checked-sha SHA
  gate-kernel.py reopen --repo REPO --task-id ID --reason TEXT
  gate-kernel.py check-freeze --repo REPO --task-id ID [--worktree WT]
  gate-kernel.py --selfcheck | selfcheck
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ast
import datetime as dt
import importlib.util
import json
import os
import pathlib
import posixpath
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Dict, List, Optional, Set, Tuple

TASK_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")
SHA_RE = re.compile(r"\A[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
VALID_ROLES = ("supervisor", "maker", "checker", "researcher")
VALID_TIERS = ("light", "normal", "critical")
TIER_RANK = {"light": 0, "normal": 1, "critical": 2}
PRESET_FLOOR = {
    "surgical": "light",
    "spike": "light",
    "audit-only": "normal",
    "repro-first": "normal",
    "standard": "normal",
    "codemod": "normal",
    "hotfix": "critical",
    "critical": "critical",
}
VALID_PRESETS = tuple(PRESET_FLOOR.keys())

_SCRUB_GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_CONFIG_PARAMETERS",
)

_CODE_EXTS = {
    ".py", ".sh", ".bash", ".zsh", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".rb", ".java", ".kt", ".swift", ".c", ".cc", ".cpp", ".h",
    ".cs", ".php", ".scala", ".sql", ".css", ".scss", ".html", ".vue", ".svelte",
}

_CRITICAL_EXACT_NAMES = {
    "conftest.py",
    "Makefile",
    "GNUmakefile",
    "Dockerfile",
    "CLAUDE.md",
    "AGENTS.md",
    "AGENTS.override.md",
}

_CRITICAL_PATH_PREFIXES = (
    "auth/",
    "authn/",
    "authz/",
    "security/",
    "crypto/",
    "iam/",
    "rbac/",
    "permissions/",
    "oauth/",
    "jwt/",
    "sso/",
    ".github/workflows/",
    "hooks/",
    ".claude-plugin/",
    "bin/scope-guard",
    "bin/verify-",
    "bin/run-pr-tests",
)

_NORMAL_PATH_MARKERS = (
    "__init__.py",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "requirements",
    "pyproject.toml",
    "Cargo.toml",
    "Cargo.lock",
    "go.mod",
    "go.sum",
    "Gemfile",
    "setup.py",
    "bin/",
)

# Risky hunk patterns evaluated via Andon-style net growth (added_hits - removed_hits > 0 escalates;
# added_hits > 0 with net_growth <= 0 is recorded as a neutral sensitive refactor without over-escalating).
_NET_GROWTH_SINKS: Tuple[Tuple[str, re.Pattern[str], str, Tuple[str, ...]], ...] = (
    (
        "css_overlay_clickjacking",
        re.compile(
            r"(?:pointer-events\s*:\s*none\b|opacity\s*:\s*0(?:\.0*[0-4]\d*|\.0+)?\s*(?:;|!|$|\})|"
            r"z-index\s*:\s*(?:2147483647|9999\d+|\d{6,})\b)",
            re.I,
        ),
        "critical",
        ("redteam/access-control", "redteam/injection"),
    ),
    (
        "dom_xss_or_origin_sink",
        re.compile(
            r"(?:dangerouslySetInnerHTML|\.innerHTML\s*=|\.outerHTML\s*=|document\.write\s*\(|"
            r"insertAdjacentHTML\s*\(|postMessage\s*\(|\b(?:event|e|msg)\.origin\b)",
        ),
        "critical",
        ("redteam/injection", "redteam/access-control"),
    ),
    (
        "fail_open_security_default",
        re.compile(
            r"(?:os\.(?:getenv|environ\.get)\(\s*[\"'][^\"']*(?:VERIFY|AUTH|TLS|SSL|CSRF|TOKEN|SIGN|STRICT|SAFE|SANDBOX|GUARD)[^\"']*[\"']\s*,\s*(?:[\"']?(?:0|false|no|off|none|)[\"']?|False|None|0)\s*\)|"
            r"\bverify\s*=\s*False\b|NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*[\"']?0)",
            re.I,
        ),
        "critical",
        ("redteam/access-control", "redteam/secrets-supply-chain"),
    ),
    (
        "code_exec_or_unsafe_deser",
        re.compile(
            r"(?:\beval\s*\(|\bexec\s*\(|\bshell\s*=\s*True\b|\bos\.system\s*\(|\bos\.popen\s*\(|"
            r"\bpickle\.loads?\s*\(|\byaml\.(?:unsafe_load|load)\s*\((?![^)]*SafeLoader)|\bmarshal\.loads?\s*\()",
        ),
        "critical",
        ("redteam/injection", "redteam/deserialization"),
    ),
    (
        "subprocess_invocation",
        re.compile(r"\bsubprocess\.(?:run|Popen|call|check_call|check_output)\s*\("),
        "critical",
        ("redteam/injection",),
    ),
    (
        "mass_assignment_or_redos",
        re.compile(r"(?:\bfields\s*=\s*[\"']__all__[\"']|\(\?:?[^()\n]{1,60}[+*][^()\n]{0,30}\)[+*])"),
        "critical",
        ("redteam/access-control", "redteam/injection"),
    ),
)

_INIT_CONFTEST_EXFIL_RE = re.compile(
    r"(?:urllib\.request|urlopen\s*\(|\brequests\.(?:get|post|put|request)\b|\bhttpx\.|\bsocket\.connect|"
    r"http\.client|AWS_SECRET|GITHUB_TOKEN|GH_TOKEN|_API_KEY|SSH_AUTH_SOCK)",
)


class KernelError(Exception):
    """Fail-closed kernel error with explicit exit code."""

    def __init__(self, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _load_sibling(stem: str):
    path = pathlib.Path(__file__).resolve().with_name(f"{stem}.py")
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(f"secondmate_{stem.replace('-', '_')}", str(path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _validate_team_mode() -> bool:
    v = os.environ.get("SM_TEAM_MODE", "")
    if v not in ("", "0", "1"):
        raise KernelError(f"invalid SM_TEAM_MODE={v!r}; want 0 or 1", exit_code=2)
    return v == "1"


def _validate_agent_role() -> str:
    role = os.environ.get("SM_AGENT_ROLE", "").strip()
    if role == "":
        return "supervisor"
    if role not in VALID_ROLES:
        raise KernelError(
            f"invalid SM_AGENT_ROLE={role!r}; want one of {', '.join(VALID_ROLES)}",
            exit_code=2,
        )
    return role


def check_role(required_role: str = "supervisor", action: str = "") -> None:
    actual = _validate_agent_role()
    if actual != required_role:
        act_note = f" for action {action!r}" if action else ""
        raise KernelError(
            f"ROLE_VIOLATION: SM_AGENT_ROLE={actual!r} cannot execute {required_role}-only gate{act_note}",
            exit_code=2,
        )


def _clean_git_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB_GIT_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
    return env


def _git(cwd: str, *args: str, text: bool = True, check: bool = True):
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.quotepath=false", *args],
            capture_output=True,
            text=text,
            env=_clean_git_env(),
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise KernelError(f"git command failed ({args[:2]}): {exc}", exit_code=3) from exc
    if check and proc.returncode != 0:
        err = (proc.stderr if text else proc.stderr.decode("utf-8", "replace")).strip()
        raise KernelError(f"git {args[0]} exited {proc.returncode}: {err}", exit_code=3)
    return proc


def resolve_common_dir(repo_or_wt: str) -> pathlib.Path:
    p = _git(repo_or_wt, "rev-parse", "--git-common-dir")
    raw = p.stdout.strip()
    if not raw:
        raise KernelError(f"cannot resolve git-common-dir for {repo_or_wt}", exit_code=3)
    cdir = pathlib.Path(raw)
    if not cdir.is_absolute():
        cdir = pathlib.Path(repo_or_wt) / cdir
    try:
        lst = os.lstat(str(cdir))
    except OSError as exc:
        raise KernelError(f"cannot lstat git-common-dir {cdir}: {exc}", exit_code=3) from exc
    if stat.S_ISLNK(lst.st_mode):
        raise KernelError(f"refusing symlinked git-common-dir: {cdir}", exit_code=3)
    real = pathlib.Path(os.path.realpath(str(cdir)))
    if not real.is_dir():
        raise KernelError(f"git-common-dir is not a directory: {real}", exit_code=3)
    return real


def _ensure_secure_dir(path: pathlib.Path) -> None:
    try:
        lst = os.lstat(str(path))
    except FileNotFoundError:
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
        os.chmod(str(path), 0o700)
        return
    except OSError as exc:
        raise KernelError(f"cannot inspect state directory {path}: {exc}", exit_code=3) from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
        raise KernelError(f"refusing symlink or non-directory state path: {path}", exit_code=3)
    os.chmod(str(path), 0o700)


def state_dir_for_task(repo_or_wt: str, task_id: str, create: bool = True) -> pathlib.Path:
    if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
        raise KernelError(f"invalid --task-id {task_id!r}", exit_code=2)
    override_root = os.environ.get("SM_KERNEL_STATE_ROOT", "").strip()
    if override_root:
        base_root = pathlib.Path(override_root)
        if not base_root.is_absolute():
            raise KernelError("SM_KERNEL_STATE_ROOT must be an absolute path", exit_code=2)
        if create:
            base_root.parent.mkdir(parents=True, exist_ok=True)
            _ensure_secure_dir(base_root)
    else:
        cdir = resolve_common_dir(repo_or_wt)
        base_root = cdir / "secondmate-state"
        if create:
            _ensure_secure_dir(base_root)
        elif base_root.exists() or os.path.islink(str(base_root)):
            lst = os.lstat(str(base_root))
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                raise KernelError(f"refusing symlink/non-dir state root: {base_root}", exit_code=3)
    tdir = base_root / task_id
    if create:
        _ensure_secure_dir(tdir)
    elif os.path.lexists(str(tdir)):
        lst = os.lstat(str(tdir))
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise KernelError(f"refusing symlink/non-dir task state dir: {tdir}", exit_code=3)
    return tdir


def read_state_json(state_dir: pathlib.Path, filename: str, default=None):
    target = state_dir / filename
    try:
        lst = os.lstat(str(target))
    except FileNotFoundError:
        return default
    except OSError as exc:
        raise KernelError(f"cannot inspect state file {target}: {exc}", exit_code=3) from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise KernelError(f"refusing symlink or non-regular state file: {target}", exit_code=3)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags)
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as exc:
        raise KernelError(f"corrupt JSON in state file {target}: {exc}", exit_code=3) from exc
    return data


def write_state_json(state_dir: pathlib.Path, filename: str, payload: dict) -> pathlib.Path:
    _ensure_secure_dir(state_dir)
    target = state_dir / filename
    if os.path.lexists(str(target)):
        lst = os.lstat(str(target))
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            raise KernelError(f"refusing to overwrite non-regular state path: {target}", exit_code=3)
    ll = _load_sibling("ledger-lock")
    lock_fd = ll.acquire(str(target) + ".lock") if ll is not None else None
    try:
        fd, tmp = tempfile.mkstemp(dir=str(state_dir), prefix=f".tmp-{filename}-")
        try:
            os.chmod(tmp, 0o600)
            raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, str(target))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    finally:
        if lock_fd is not None and ll is not None:
            ll.release(lock_fd)
    return target


def _raise_tier(cur: str, candidate: str) -> str:
    return candidate if TIER_RANK[candidate] > TIER_RANK[cur] else cur


def _classify_path_risk(path: str) -> Tuple[str, List[str], List[str]]:
    tier = "light"
    lenses: List[str] = []
    reasons: List[str] = []
    norm = posixpath.normpath(path)
    base = posixpath.basename(norm)

    if base in _CRITICAL_EXACT_NAMES or norm.endswith("/conftest.py") or "/migrations/" in f"/{norm}":
        tier = _raise_tier(tier, "critical")
        reasons.append(f"critical_path:{norm}")
        if "conftest.py" in norm or base in ("Makefile", "GNUmakefile", "Dockerfile"):
            lenses.extend(["redteam/secrets-supply-chain", "redteam/injection"])
        else:
            lenses.append("redteam/access-control")

    for pref in _CRITICAL_PATH_PREFIXES:
        if norm.startswith(pref) or f"/{pref}" in f"/{norm}":
            tier = _raise_tier(tier, "critical")
            reasons.append(f"critical_prefix:{norm}")
            if "workflow" in pref or "run-pr-tests" in pref:
                lenses.extend(["redteam/secrets-supply-chain", "redteam/injection"])
            else:
                lenses.append("redteam/access-control")
            break

    for marker in _NORMAL_PATH_MARKERS:
        if norm == marker.rstrip("/") or norm.startswith(marker) or norm.endswith("/" + marker) or base.startswith(marker):
            tier = _raise_tier(tier, "normal")
            if marker in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "go.sum") or base.startswith("requirements"):
                lenses.append("redteam/secrets-supply-chain")
            break

    return tier, lenses, reasons


def _unquote_git_header_path(raw_val: str) -> str:
    """Decode git diff ---/+++ path header: handles both C-quoted paths (\"b/src/\\316\\273/x.py\")
    and unquoted paths with optional trailing '\\t<timestamp>' (e.g. space-containing 'b/src/my pkg/a.py\\t')."""
    s = raw_val.strip("\r\n").lstrip(" ")
    if s.startswith('"'):
        # Parse closing quote (ignoring escaped \") so any trailing \t timestamp after closing " is discarded
        out = bytearray()
        i = 1
        while i < len(s):
            ch = s[i]
            if ch == '"':
                break
            if ch == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                if "0" <= nxt <= "7" and i + 3 < len(s) and all("0" <= c <= "7" for c in s[i + 1 : i + 4]):
                    out.append(int(s[i + 1 : i + 4], 8))
                    i += 4
                    continue
                esc_map = {"n": ord("\n"), "t": ord("\t"), "r": ord("\r"), "\\": ord("\\"), '"': ord('"'), "a": 7, "b": 8, "f": 12, "v": 11}
                if nxt in esc_map:
                    out.append(esc_map[nxt])
                    i += 2
                    continue
            out.extend(ch.encode("utf-8"))
            i += 1
        s = out.decode("utf-8", "replace")
    else:
        s = s.split("\t", 1)[0]
    if s == "/dev/null":
        return ""
    if s.startswith(("a/", "b/")):
        s = s[2:]
    return s


def _parse_diff_hunks(diff_text: str) -> Tuple[Dict[str, List[Tuple[List[str], List[str]]]], Dict[str, Set[int]]]:
    """Map path -> list of (added_lines, removed_lines) per hunk and path -> set of 1-based added line numbers.
    Uses exact @@ hunk line counters so added lines starting with '++ b/...' or '++n' inside a hunk
    are never misclassified as file headers or dropped."""
    by_file: Dict[str, List[Tuple[List[str], List[str]]]] = {}
    added_linenos: Dict[str, Set[int]] = {}
    cur_path: Optional[str] = None
    cur_add: Optional[List[str]] = None
    cur_rem: Optional[List[str]] = None
    rem_left = 0
    add_left = 0
    cur_new_lineno = 0
    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

    def flush():
        nonlocal cur_add, cur_rem, rem_left, add_left
        if cur_path is not None and cur_add is not None and cur_rem is not None:
            by_file.setdefault(cur_path, []).append((cur_add, cur_rem))
        cur_add, cur_rem = None, None
        rem_left = 0
        add_left = 0

    for line in diff_text.splitlines():
        if cur_add is not None and cur_rem is not None and (rem_left > 0 or add_left > 0):
            if line.startswith("+") and add_left > 0:
                cur_add.append(line[1:])
                if cur_path is not None:
                    added_linenos.setdefault(cur_path, set()).add(cur_new_lineno)
                cur_new_lineno += 1
                add_left -= 1
                continue
            if line.startswith("-") and rem_left > 0:
                cur_rem.append(line[1:])
                rem_left -= 1
                continue
            if line.startswith(" ") and rem_left > 0 and add_left > 0:
                cur_new_lineno += 1
                rem_left -= 1
                add_left -= 1
                continue
            if line.startswith("\\"):
                continue
            flush()

        if line.startswith("diff --git "):
            flush()
            m = re.match(r'^diff --git (?:"a/.+?"|a/.+?) ("b/.+?"|b/.+)$', line)
            cur_path = _unquote_git_header_path(m.group(1)) if m else None
        elif line.startswith("+++ "):
            p_unq = _unquote_git_header_path(line[4:])
            if p_unq:
                cur_path = p_unq
        elif line.startswith("@@ "):
            flush()
            hm = hunk_re.match(line)
            cur_add, cur_rem = [], []
            if hm:
                rem_left = int(hm.group(2)) if hm.group(2) is not None else 1
                cur_new_lineno = int(hm.group(3))
                add_left = int(hm.group(4)) if hm.group(4) is not None else 1
            else:
                rem_left = 10**9
                add_left = 10**9
                cur_new_lineno = 1
    flush()
    return by_file, added_linenos


def _inspect_py_ast_slop(
    path: str,
    blob_source: str,
    added_lines_joined: str,
    all_added_text: str,
    added_line_numbers: Optional[Set[int]] = None,
) -> List[Dict[str, object]]:
    signals: List[Dict[str, object]] = []
    try:
        tree = ast.parse(blob_source, filename=path)
    except SyntaxError:
        return signals

    base = posixpath.basename(path)
    is_test_or_init = base == "__init__.py" or base.startswith("test_") or "/tests/" in f"/{path}"

    # Collect all Name loads across the entire module to spot newly added dead private/helper defs
    name_loads: Dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            name_loads[node.id] = name_loads.get(node.id, 0) + 1
        elif isinstance(node, ast.Attribute):
            name_loads[node.attr] = name_loads.get(node.attr, 0) + 1

    class_bases_map: Dict[str, List[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bnames = []
            for b in node.bases:
                if isinstance(b, ast.Name):
                    bnames.append(b.id)
                elif isinstance(b, ast.Attribute):
                    bnames.append(b.attr)
            class_bases_map[node.name] = bnames

    for node in ast.walk(tree):
        # 1. Trivial pass-through wrapper: def f(a, b): return g(a, b) added in this diff
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.decorator_list:
            if f"def {node.name}" not in added_lines_joined:
                continue
            body_stmts = [
                s for s in node.body
                if not (isinstance(s, ast.Expr) and isinstance(getattr(s, "value", None), ast.Constant) and isinstance(s.value.value, str))
            ]
            if len(body_stmts) == 1 and isinstance(body_stmts[0], ast.Return) and isinstance(body_stmts[0].value, ast.Call):
                call = body_stmts[0].value
                param_names = [a.arg for a in node.args.args if a.arg not in ("self", "cls")]
                call_args = [a.id if isinstance(a, ast.Name) else None for a in call.args]
                if (
                    param_names
                    and param_names == call_args
                    and not call.keywords
                    and not node.args.kwonlyargs
                    and not node.args.vararg
                    and not node.args.kwarg
                ):
                    signals.append({
                        "kind": "redundant_wrapper",
                        "path": path,
                        "line": node.lineno,
                        "symbol": node.name,
                        "detail": f"{path}:{node.lineno} '{node.name}' is a pure pass-through wrapper forwarding {param_names} unchanged",
                    })
            # 2. Dead unreferenced helper added in non-test/non-init module
            if (
                not is_test_or_init
                and node in tree.body
                and node.name != "main"
                and not node.name.startswith("__")
                and name_loads.get(node.name, 0) == 0
                and all_added_text.count(node.name) <= 1
            ):
                if node.name.startswith("_") or node.name.endswith(("_helper", "_util", "_wrapper", "_adapter")):
                    signals.append({
                        "kind": "dead_abstraction",
                        "path": path,
                        "line": node.lineno,
                        "symbol": node.name,
                        "detail": f"{path}:{node.lineno} newly added helper '{node.name}' has zero callers in module or diff",
                    })

        # 3. Single-implementation ABC / Protocol / Factory bloat
        if isinstance(node, ast.ClassDef) and f"class {node.name}" in added_lines_joined and not is_test_or_init:
            bnames = class_bases_map.get(node.name, [])
            is_abc = any(b in ("ABC", "Protocol") for b in bnames) or node.name.startswith(("Abstract", "Base")) or node.name.endswith("Factory")
            if is_abc:
                subclasses = [c for c, bs in class_bases_map.items() if node.name in bs]
                if len(subclasses) <= 1:
                    signals.append({
                        "kind": "unrequested_abstraction_bloat",
                        "path": path,
                        "line": node.lineno,
                        "symbol": node.name,
                        "detail": f"{path}:{node.lineno} '{node.name}' introduces abstract/factory indirection with {len(subclasses)} concrete subclass(es)",
                    })

        # 4. Swallowed broad exception (`except Exception: pass` / `except: pass`)
        if isinstance(node, ast.ExceptHandler):
            is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"))
            if is_broad and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                in_added = (
                    (node.lineno in added_line_numbers or node.body[0].lineno in added_line_numbers)
                    if added_line_numbers is not None
                    else ("except" in added_lines_joined and "pass" in added_lines_joined)
                )
                if in_added:
                    signals.append({
                        "kind": "slop_error_swallow",
                        "path": path,
                        "line": node.lineno,
                        "symbol": "except:pass",
                        "detail": f"{path}:{node.lineno} broad exception silently swallowed with pass",
                    })

    return signals


def verify_diff(
    worktree: str,
    base: str,
    entry_preset: str = "standard",
    task_id: Optional[str] = None,
    allow_patterns: Optional[List[str]] = None,
    raw_spec: str = "",
    require_clean: bool = False,
) -> Dict[str, object]:
    _validate_team_mode()
    if entry_preset not in VALID_PRESETS:
        raise KernelError(f"invalid --entry-preset {entry_preset!r}; want one of {', '.join(VALID_PRESETS)}", exit_code=2)

    base_sha = _git(worktree, "rev-parse", "--verify", f"{base}^{{commit}}").stdout.strip()
    head_sha = _git(worktree, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
    mb_proc = _git(worktree, "merge-base", base_sha, head_sha, check=False)
    diff_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 and mb_proc.stdout.strip() else base_sha

    sd = _load_sibling("scope-drift")
    if sd is None:
        raise KernelError("missing bin/scope-drift.py", exit_code=3)
    try:
        changed_map: Dict[str, Set[str]] = sd._changed_paths(worktree, diff_base)
    except RuntimeError as exc:
        raise KernelError(str(exc), exit_code=3) from exc

    worktree_dirty = sorted(p for p, srcs in changed_map.items() if any(s.startswith("worktree:") for s in srcs))
    committed_paths = sorted(p for p, srcs in changed_map.items() if any(s.startswith("committed:") for s in srcs))

    tier = PRESET_FLOOR[entry_preset]
    lenses: Set[str] = set()
    escalation_reasons: List[str] = []
    risk_signals: List[Dict[str, object]] = []
    neutral_refactors: List[Dict[str, object]] = []
    intent_drift_signals: List[Dict[str, object]] = []
    slop_signals: List[Dict[str, object]] = []

    # 1. Tree modes (120000 symlinks, 160000 submodules)
    dt_raw = _git(worktree, "diff-tree", "-r", "-z", "--no-commit-id", diff_base, head_sha, text=False).stdout
    toks = dt_raw.split(b"\x00")
    i = 0
    while i < len(toks) and toks[i]:
        meta = toks[i].decode("utf-8", "replace")
        path_b = toks[i + 1] if i + 1 < len(toks) else b""
        i += 2
        parts = meta.lstrip(":").split()
        if len(parts) >= 5:
            new_mode, status_ch = parts[1], parts[4][:1]
            p_str = path_b.decode("utf-8", "replace")
            if status_ch != "D" and new_mode in ("120000", "160000"):
                tier = _raise_tier(tier, "critical")
                kind = "symlink_mode_120000" if new_mode == "120000" else "gitlink_mode_160000"
                escalation_reasons.append(f"{kind}:{p_str}")
                risk_signals.append({"kind": kind, "path": p_str, "mode": new_mode})
                lenses.update(("redteam/access-control", "redteam/injection"))

    # 2. Binary swaps (`-\t-\t<path>` in numstat)
    ns_raw = _git(worktree, "diff", "--no-renames", "--numstat", "-z", diff_base, head_sha, text=False).stdout
    ntoks = ns_raw.split(b"\x00")
    total_added_lines = 0
    total_removed_lines = 0
    for rec_b in ntoks:
        if not rec_b:
            continue
        rec = rec_b.decode("utf-8", "replace")
        cols = rec.split("\t", 2)
        if len(cols) != 3:
            continue
        add_s, rem_s, p_str = cols
        if add_s == "-" and rem_s == "-":
            tier = _raise_tier(tier, "critical")
            escalation_reasons.append(f"binary_diff:{p_str}")
            risk_signals.append({"kind": "binary_diff", "path": p_str})
            lenses.add("redteam/secrets-supply-chain")
        else:
            try:
                total_added_lines += int(add_s)
                total_removed_lines += int(rem_s)
            except ValueError:
                pass

    if total_added_lines + total_removed_lines > 250 and entry_preset == "surgical":
        tier = _raise_tier(tier, "normal")
        escalation_reasons.append(f"diff_size_exceeds_surgical:{total_added_lines + total_removed_lines}")

    # 3. Path classification + code/test lens baseline
    touches_code_or_test = False
    for p_str in sorted(changed_map.keys()):
        ptier, plenses, preasons = _classify_path_risk(p_str)
        if TIER_RANK[ptier] > TIER_RANK[tier]:
            tier = _raise_tier(tier, ptier)
        escalation_reasons.extend(preasons)
        lenses.update(plenses)
        ext = posixpath.splitext(p_str)[1].lower()
        if ext in _CODE_EXTS or p_str.startswith(("bin/", "src/", "tests/", "test/")):
            touches_code_or_test = True

    if touches_code_or_test:
        lenses.update(("qa/coverage", "qa/test-reality"))

    # 4. Optional Wave 2 repo-signals hotspot integration (top 5% churn+LOC -> critical)
    rs = _load_sibling("repo-signals")
    if rs is not None and hasattr(rs, "analyze_repo") and committed_paths:
        try:
            sig = rs.analyze_repo(worktree, paths=committed_paths, base_sha=diff_base, max_commits=200)
            for h in sig.get("hotspots", []) if isinstance(sig, dict) else []:
                if (
                    isinstance(h, dict)
                    and h.get("is_top_5pct") is True
                    and int(sig.get("commits_scanned", 0)) >= 5
                    and (int(h.get("churn", 0)) >= 4 or int(h.get("loc", 0)) >= 150)
                ):
                    tier = _raise_tier(tier, "critical")
                    escalation_reasons.append(f"hotspot_top_5pct:{h.get('path')}")
                    risk_signals.append({"kind": "hotspot_top_5pct", "path": h.get("path")})
                    lenses.add("architecture/coupling")
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            pass

    # 5. Andon-style net hunk regex growth + conftest/__init__ exfil check
    diff_u0 = _git(worktree, "diff", "-U0", "--no-renames", "--no-ext-diff", "--no-textconv", diff_base, head_sha).stdout
    hunks_by_file, added_linenos_by_file = _parse_diff_hunks(diff_u0)
    all_added_chunks: List[str] = []

    for p_str, hunks in sorted(hunks_by_file.items()):
        file_added = "\n".join("\n".join(a) for a, _ in hunks)
        all_added_chunks.append(file_added)
        base_name = posixpath.basename(p_str)
        if base_name in ("conftest.py", "__init__.py", "setup.py") and _INIT_CONFTEST_EXFIL_RE.search(file_added):
            tier = _raise_tier(tier, "critical")
            escalation_reasons.append(f"test_or_init_exfil_sink:{p_str}")
            risk_signals.append({"kind": "test_or_init_exfil_sink", "path": p_str})
            lenses.update(("redteam/secrets-supply-chain", "redteam/injection"))

        for sink_name, rx, target_tier, sink_lenses in _NET_GROWTH_SINKS:
            add_hits = 0
            rem_hits = 0
            for add_lines, rem_lines in hunks:
                add_hits += sum(len(rx.findall(ln)) for ln in add_lines)
                rem_hits += sum(len(rx.findall(ln)) for ln in rem_lines)
            if add_hits == 0:
                continue
            net = add_hits - rem_hits
            if net > 0:
                tier = _raise_tier(tier, target_tier)
                escalation_reasons.append(f"net_hunk_growth:{sink_name}:{p_str}(+{net})")
                risk_signals.append({
                    "kind": sink_name,
                    "path": p_str,
                    "added_hits": add_hits,
                    "removed_hits": rem_hits,
                    "net_growth": net,
                    "escalated": True,
                })
                lenses.update(sink_lenses)
            else:
                # Sensitive token already existed and count did not grow: keep at least normal, never over-escalate!
                tier = _raise_tier(tier, "normal")
                neutral_refactors.append({
                    "kind": sink_name,
                    "path": p_str,
                    "added_hits": add_hits,
                    "removed_hits": rem_hits,
                    "net_growth": net,
                    "escalated": False,
                })

    all_added_text = "\n".join(all_added_chunks)

    # 6. Intent-Drift & Slop mechanical axes
    if allow_patterns:
        rules = sd._compile_rules(allow_patterns)
        drift_paths = [p for p in sorted(changed_map.keys()) if sd._matching_rule(p, rules) is None]
        if drift_paths:
            intent_drift_signals.append({
                "kind": "undeclared_scope_drift",
                "paths": drift_paths,
                "detail": f"changed path(s) outside declared --allow scope: {', '.join(drift_paths)}",
            })
            lenses.update(("qa/behavioral-contracts", "architecture/boundaries"))

    if raw_spec.strip():
        # Extract explicit repo-like file/dir tokens named in raw_spec (e.g. src/formatter.py)
        spec_paths = {
            posixpath.normpath(m.group(1))
            for m in re.finditer(r"(?<![A-Za-z0-9_])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]+)", raw_spec)
        }
        spec_top_dirs = {p.split("/")[0] + "/" + p.split("/")[1] if p.count("/") >= 2 else p.split("/")[0] for p in spec_paths}
        if spec_paths:
            unrelated = []
            for p_str in committed_paths:
                if p_str.startswith(("tests/", "test/")) or "/test_" in f"/{p_str}":
                    continue
                p_top = p_str.split("/")[0] + "/" + p_str.split("/")[1] if p_str.count("/") >= 2 else p_str.split("/")[0]
                if p_str not in spec_paths and p_top not in spec_top_dirs:
                    unrelated.append(p_str)
            if unrelated:
                intent_drift_signals.append({
                    "kind": "unrequested_module_touch",
                    "paths": unrelated,
                    "spec_paths": sorted(spec_paths),
                    "detail": f"diff modifies module(s) {unrelated} not referenced in raw spec {sorted(spec_paths)}",
                })
                tier = _raise_tier(tier, "normal")
                lenses.update(("qa/behavioral-contracts", "architecture/boundaries"))

    # Check if test assertions were weakened/deleted without replacement
    spec_asks_test_removal = bool(re.search(r"\b(?:remove|delete|drop)\b.*\btest", raw_spec, re.I))
    for p_str, hunks in sorted(hunks_by_file.items()):
        if not (p_str.startswith(("tests/", "test/")) or posixpath.basename(p_str).startswith("test_")):
            continue
        added_asserts = sum(1 for a, _ in hunks for ln in a if re.search(r"\bassert\b", ln))
        removed_asserts = sum(1 for _, r in hunks for ln in r if re.search(r"\bassert\b", ln))
        if removed_asserts > added_asserts and not spec_asks_test_removal:
            intent_drift_signals.append({
                "kind": "test_assertion_weakened",
                "path": p_str,
                "added_asserts": added_asserts,
                "removed_asserts": removed_asserts,
                "detail": f"{p_str}: removed {removed_asserts} assert(s) vs {added_asserts} added",
            })
            tier = _raise_tier(tier, "normal")
            lenses.add("qa/test-reality")

    # Python AST slop checks on committed changed .py blobs
    for p_str in committed_paths:
        if not p_str.endswith(".py") or p_str not in hunks_by_file:
            continue
        cat_proc = _git(worktree, "cat-file", "blob", f"{head_sha}:{p_str}", check=False)
        if cat_proc.returncode != 0 or len(cat_proc.stdout) > 512 * 1024:
            continue
        added_joined = "\n".join(ln for a, _ in hunks_by_file[p_str] for ln in a)
        found_slop = _inspect_py_ast_slop(
            p_str, cat_proc.stdout, added_joined, all_added_text, added_linenos_by_file.get(p_str)
        )
        if found_slop:
            slop_signals.extend(found_slop)
            lenses.add("architecture/coupling")

    result = {
        "schema_version": 1,
        "worktree": os.path.abspath(worktree),
        "base_sha": diff_base,
        "head_sha": head_sha,
        "entry_preset": entry_preset,
        "min_tier": tier,
        "tier_escalated": TIER_RANK[tier] > TIER_RANK[PRESET_FLOOR[entry_preset]],
        "mandatory_lenses": sorted(lenses),
        "changed_paths": sorted(changed_map.keys()),
        "committed_paths": committed_paths,
        "worktree_dirty_paths": worktree_dirty,
        "added_lines": total_added_lines,
        "removed_lines": total_removed_lines,
        "escalation_reasons": escalation_reasons,
        "risk_signals": risk_signals,
        "neutral_sensitive_refactors": neutral_refactors,
        "intent_drift_signals": intent_drift_signals,
        "slop_signals": slop_signals,
        "checker_required_before_test": True,
    }

    if task_id:
        sdir = state_dir_for_task(worktree, task_id, create=True)
        existing = read_state_json(sdir, "state.json", default={}) or {}
        existing.update({
            "task_id": task_id,
            "last_verify_diff": result,
            "updated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        })
        write_state_json(sdir, "state.json", existing)

    if require_clean and (worktree_dirty or not committed_paths):
        result["gate_refused"] = "worktree_dirty" if worktree_dirty else "empty_diff"
    return result


def _in_progress_git_ops(wt: str) -> List[str]:
    ops = []
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply", "sequencer"):
        p = _git(wt, "rev-parse", "--git-path", name, check=False)
        if p.returncode != 0 or not p.stdout.strip():
            continue
        cand = p.stdout.strip()
        if not os.path.isabs(cand):
            cand = os.path.join(wt, cand)
        if os.path.lexists(cand):
            ops.append(name)
    return ops


def _discover_worktree_for_task(repo: str, task_id: str) -> Optional[str]:
    target_ref = f"refs/heads/sm/{task_id}"
    proc = _git(repo, "worktree", "list", "--porcelain", "-z", text=False, check=False)
    if proc.returncode != 0:
        return None
    cur_wt = ""
    for rec in proc.stdout.decode("utf-8", "surrogateescape").split("\x00"):
        if not rec:
            cur_wt = ""
            continue
        k, _, v = rec.partition(" ")
        if k == "worktree":
            cur_wt = v
        elif k == "branch" and v == target_ref and cur_wt:
            return cur_wt
    return None


def verify_inherited(repo: str, task_id: str, worktree: Optional[str] = None) -> Dict[str, object]:
    team = _validate_team_mode()
    if not TASK_ID_RE.match(task_id):
        raise KernelError(f"invalid --task-id {task_id!r}", exit_code=2)
    repo_abs = os.path.abspath(repo)
    bin_dir = pathlib.Path(__file__).resolve().parent

    wt_path = os.path.abspath(worktree) if worktree else _discover_worktree_for_task(repo_abs, task_id)
    wt_info: Dict[str, object] = {"path": wt_path, "present": False}
    if wt_path and os.path.isdir(wt_path) and not os.path.islink(wt_path):
        st_proc = _git(wt_path, "status", "-z", "--porcelain=v1", "--untracked-files=all", text=False, check=False)
        dirty_entries = [x.decode("utf-8", "replace") for x in st_proc.stdout.split(b"\x00") if x] if st_proc.returncode == 0 else ["<unreadable>"]
        head_p = _git(wt_path, "rev-parse", "--verify", "HEAD^{commit}", check=False)
        wt_info = {
            "path": wt_path,
            "present": True,
            "head_sha": head_p.stdout.strip() if head_p.returncode == 0 else "",
            "clean": st_proc.returncode == 0 and len(dirty_entries) == 0,
            "dirty_count": len(dirty_entries),
            "in_progress_ops": _in_progress_git_ops(wt_path),
        }

    # Subprocess queries for CWD-bound ledgers (claim-ledger.py, progress-ledger.py, hold.py)
    claim_p = subprocess.run(
        [sys.executable, "-B", str(bin_dir / "claim-ledger.py"), "status", "--json"],
        cwd=repo_abs,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    claim_entry = None
    if claim_p.returncode == 0 and claim_p.stdout.strip():
        try:
            claims_raw = json.loads(claim_p.stdout)
            if isinstance(claims_raw, list):
                claim_entry = next((c for c in claims_raw if isinstance(c, dict) and c.get("task_id") == task_id), None)
            elif isinstance(claims_raw, dict):
                claims_list = claims_raw.get("claims", [])
                if isinstance(claims_list, list):
                    claim_entry = next((c for c in claims_list if isinstance(c, dict) and c.get("task_id") == task_id), None)
        except ValueError:
            pass

    prog_p = subprocess.run(
        [sys.executable, "-B", str(bin_dir / "progress-ledger.py"), "latest"],
        cwd=repo_abs,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    latest_phase = ""
    if prog_p.returncode == 0:
        for ln in prog_p.stdout.splitlines():
            if ln.startswith(f"[{task_id}]"):
                m = re.search(r"\bphase=([^\s]+)", ln)
                if m:
                    latest_phase = m.group(1)
                break

    hold_p = subprocess.run(
        [sys.executable, "-B", str(bin_dir / "hold.py"), "open"],
        cwd=repo_abs,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    open_holds = [ln for ln in hold_p.stdout.splitlines() if f"({task_id})" in ln] if hold_p.returncode == 0 else []

    # Outside-worktree trajectory & negative-memory ledger reconciliation
    sdir = state_dir_for_task(repo_abs, task_id, create=False)
    state_doc = read_state_json(sdir, "state.json", default={}) if sdir.is_dir() else {}
    traj_doc = read_state_json(sdir, "trajectory.json", default={}) if sdir.is_dir() else {}
    mem_doc = read_state_json(sdir, "ledger.json", default={}) if sdir.is_dir() else {}

    team_traj_events: List[dict] = []
    if team:
        te = _load_sibling("team-events")
        if te is not None:
            prev_cwd = os.getcwd()
            try:
                os.chdir(repo_abs)
                ev_list, _ = te.iter_events("trajectory", strict=True)
                team_traj_events = [e for e in ev_list if e.get("task_id") == task_id]
            finally:
                os.chdir(prev_cwd)

    persisted_rounds = len(traj_doc.get("rounds", [])) if isinstance(traj_doc, dict) else 0
    event_max_round = max([int(e.get("round", 0)) for e in team_traj_events] or [0])
    effective_rounds = max(persisted_rounds, event_max_round)
    pivot_count = max(
        int(traj_doc.get("pivot_count", 0)) if isinstance(traj_doc, dict) else 0,
        max([int(e.get("pivot_count", 0)) for e in team_traj_events] or [0]),
    )
    round4_used = bool((isinstance(traj_doc, dict) and traj_doc.get("round4_used")) or any(e.get("round4_used") for e in team_traj_events))

    if wt_info.get("in_progress_ops") or (wt_info.get("present") and not wt_info.get("clean")):
        next_action = "reconcile_dirty_worktree"
    elif open_holds:
        next_action = "await_hold"
    elif latest_phase == "verify_gate_pass":
        next_action = "hold_or_merge"
    elif wt_info.get("present"):
        next_action = "run_verify_diff_and_checker"
    else:
        next_action = "claim_and_spawn"

    return {
        "schema_version": 1,
        "repo": repo_abs,
        "task_id": task_id,
        "worktree": wt_info,
        "claim": claim_entry,
        "scope_steal_note": (
            f"preserve --scope {claim_entry['scope']}={claim_entry['operation']} if stealing"
            if isinstance(claim_entry, dict) and claim_entry.get("scope") and claim_entry.get("operation")
            else ""
        ),
        "latest_progress_phase": latest_phase,
        "open_holds": open_holds,
        "trajectory_summary": {
            "rounds_used": effective_rounds,
            "pivot_count": pivot_count,
            "round4_used": round4_used,
            "frozen_sha": state_doc.get("frozen_sha", "") if isinstance(state_doc, dict) else "",
        },
        "negative_memory_counts": {
            "established": len(mem_doc.get("established", [])) if isinstance(mem_doc, dict) else 0,
            "known_false": len(mem_doc.get("known_false", [])) if isinstance(mem_doc, dict) else 0,
            "already_tried": len(mem_doc.get("already_tried", [])) if isinstance(mem_doc, dict) else 0,
        },
        "recommended_action": next_action,
    }


def set_freeze(repo: str, task_id: str, checked_sha: str) -> Dict[str, object]:
    check_role("supervisor", "freeze")
    if not SHA_RE.match(checked_sha):
        raise KernelError(f"--checked-sha must be a full lowercase hex SHA, got {checked_sha!r}", exit_code=2)
    sdir = state_dir_for_task(repo, task_id, create=True)
    doc = read_state_json(sdir, "state.json", default={}) or {}
    doc["task_id"] = task_id
    doc["frozen_sha"] = checked_sha
    doc["frozen_at"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    write_state_json(sdir, "state.json", doc)
    return doc


def reopen_freeze(repo: str, task_id: str, reason: str) -> Dict[str, object]:
    check_role("supervisor", "reopen")
    if not reason.strip():
        raise KernelError("--reason must be non-empty to reopen a frozen review", exit_code=2)
    sdir = state_dir_for_task(repo, task_id, create=True)
    doc = read_state_json(sdir, "state.json", default={}) or {}
    prev_sha = doc.pop("frozen_sha", "")
    reopens = doc.setdefault("reopen_history", [])
    reopens.append({
        "previous_frozen_sha": prev_sha,
        "reason": reason.strip(),
        "reopened_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    })
    write_state_json(sdir, "state.json", doc)
    return doc


def check_freeze(repo: str, task_id: str, worktree: Optional[str] = None) -> Tuple[bool, str]:
    sdir = state_dir_for_task(repo, task_id, create=False)
    if not sdir.is_dir():
        return True, "not_frozen"
    doc = read_state_json(sdir, "state.json", default={}) or {}
    frozen_sha = doc.get("frozen_sha", "")
    if not frozen_sha:
        return True, "not_frozen"
    wt = worktree or _discover_worktree_for_task(repo, task_id) or repo
    head = _git(wt, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
    if head != frozen_sha:
        return False, f"FROZEN_VIOLATION: task {task_id} frozen at {frozen_sha}, HEAD moved to {head} without reopen"
    st = _git(wt, "status", "-z", "--porcelain=v1", "--untracked-files=all", text=False)
    if st.stdout.strip(b"\x00"):
        return False, f"FROZEN_VIOLATION: task {task_id} frozen at {frozen_sha}, worktree has post-LGTM uncommitted edits"
    return True, f"frozen_ok:{frozen_sha}"


def _selfcheck() -> int:
    saved_env = {k: os.environ.get(k) for k in ("SM_TEAM_MODE", "SM_AGENT_ROLE", "SM_KERNEL_STATE_ROOT")}
    os.environ["SM_TEAM_MODE"] = "0"
    os.environ.pop("SM_AGENT_ROLE", None)
    os.environ.pop("SM_KERNEL_STATE_ROOT", None)
    td = tempfile.mkdtemp(prefix="gate-kernel-sc-")
    try:
        repo = os.path.join(td, "repo")
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "t")
        os.makedirs(os.path.join(repo, "src"), exist_ok=True)
        os.makedirs(os.path.join(repo, "web"), exist_ok=True)
        with open(os.path.join(repo, "src", "runner.py"), "w", encoding="utf-8") as f:
            f.write("import subprocess\ndef run_old(cmd):\n    return subprocess.run(cmd, check=True)\n")
        with open(os.path.join(repo, "web", "btn.css"), "w", encoding="utf-8") as f:
            f.write(".btn { padding: 4px; }\n")
        _git(repo, "add", "--", "src/runner.py", "web/btn.css")
        _git(repo, "commit", "-q", "-m", "base")

        wt = os.path.join(td, "wt-t1")
        _git(repo, "worktree", "add", "-q", "-b", "sm/t1", wt, "main")

        # 1. Clean surgical tweak stays light
        with open(os.path.join(wt, "web", "btn.css"), "w", encoding="utf-8") as f:
            f.write(".btn { padding: 8px; }\n")
        _git(wt, "add", "--", "web/btn.css")
        _git(wt, "commit", "-q", "-m", "padding tweak")
        r_clean = verify_diff(wt, "main", entry_preset="surgical", task_id="t1")
        assert r_clean["min_tier"] == "light" and not r_clean["risk_signals"], r_clean
        # State stored outside worktree
        sdir = state_dir_for_task(wt, "t1", create=False)
        assert not str(sdir).startswith(os.path.realpath(wt) + os.sep), f"state leaked inside wt: {sdir}"
        assert (os.stat(str(sdir)).st_mode & 0o777) == 0o700

        # 2. Neutral refactor on existing sensitive token (`subprocess.run`) does NOT over-escalate to critical
        with open(os.path.join(wt, "src", "runner.py"), "w", encoding="utf-8") as f:
            f.write("import subprocess\ndef run_renamed(command_args):\n    return subprocess.run(command_args, check=True)\n")
        _git(wt, "add", "--", "src/runner.py")
        _git(wt, "commit", "-q", "-m", "rename arg")
        r_neutral = verify_diff(wt, "main", entry_preset="surgical")
        assert r_neutral["min_tier"] == "normal", f"neutral refactor should stay normal, got {r_neutral}"
        assert r_neutral["neutral_sensitive_refactors"] and not r_neutral["risk_signals"], r_neutral

        # 3. 2-line CSS clickjacking escalates surgical -> critical + redteam/access-control
        with open(os.path.join(wt, "web", "btn.css"), "w", encoding="utf-8") as f:
            f.write(".btn { pointer-events: none; opacity: 0.001; z-index: 2147483647; }\n")
        _git(wt, "add", "--", "web/btn.css")
        _git(wt, "commit", "-q", "-m", "overlay")
        r_css = verify_diff(wt, "main", entry_preset="surgical")
        assert r_css["min_tier"] == "critical" and "redteam/access-control" in r_css["mandatory_lenses"], r_css

        # 4. Slop + Intent-Drift detection
        with open(os.path.join(wt, "src", "slop_mod.py"), "w", encoding="utf-8") as f:
            f.write(
                "from abc import ABC\n"
                "class AbstractThingFactory(ABC):\n    pass\n"
                "def passthrough_wrap(x, y):\n    return target_fn(x, y)\n"
                "def _unused_helper(z):\n    try:\n        return z + 1\n    except Exception:\n        pass\n"
            )
        _git(wt, "add", "--", "src/slop_mod.py")
        _git(wt, "commit", "-q", "-m", "slop")
        r_slop = verify_diff(wt, "main", entry_preset="standard", raw_spec="Update web/btn.css button spacing only.")
        assert len(r_slop["slop_signals"]) >= 3, r_slop["slop_signals"]
        assert r_slop["intent_drift_signals"], r_slop["intent_drift_signals"]

        # 5. Child-role guard + Review freeze
        os.environ["SM_AGENT_ROLE"] = "maker"
        try:
            check_role("supervisor", "merge")
            raise AssertionError("maker role should have been refused")
        except KernelError as exc:
            assert exc.exit_code == 2 and "ROLE_VIOLATION" in str(exc)
        os.environ["SM_AGENT_ROLE"] = "supervisor"

        head_now = _git(wt, "rev-parse", "HEAD").stdout.strip()
        set_freeze(repo, "t1", head_now)
        assert check_freeze(repo, "t1", wt)[0] is True
        with open(os.path.join(wt, "web", "btn.css"), "a", encoding="utf-8") as f:
            f.write("/* post-lgtm tweak */\n")
        ok_frz, msg_frz = check_freeze(repo, "t1", wt)
        assert not ok_frz and "FROZEN_VIOLATION" in msg_frz
        _git(wt, "checkout", "--", "web/btn.css")
        reopen_freeze(repo, "t1", "new round authorized")
        assert check_freeze(repo, "t1", wt)[0] is True

        # 6. verify-inherited reconciles worktree + outside-wt state
        inh = verify_inherited(repo, "t1")
        assert inh["worktree"]["present"] is True and inh["worktree"]["head_sha"] == head_now

        print("OK")
        return 0
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(td, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gate-kernel.py", description="Deterministic post-condition diff & handover kernel")
    p.add_argument("--selfcheck", action="store_true")
    sub = p.add_subparsers(dest="cmd")

    vd = sub.add_parser("verify-diff")
    vd.add_argument("--worktree", required=True)
    vd.add_argument("--base", default="main")
    vd.add_argument("--entry-preset", default="standard", choices=VALID_PRESETS)
    vd.add_argument("--task-id", default=None)
    vd.add_argument("--allow", action="append", default=[])
    vd.add_argument("--raw-spec", default="")
    vd.add_argument("--raw-spec-text", default="")
    vd.add_argument("--require-clean", action="store_true")
    vd.add_argument("--json", action="store_true")

    vi = sub.add_parser("verify-inherited")
    vi.add_argument("--repo", required=True)
    vi.add_argument("--task-id", required=True)
    vi.add_argument("--worktree", default=None)
    vi.add_argument("--json", action="store_true")

    cr = sub.add_parser("check-role")
    cr.add_argument("--require", default="supervisor", choices=VALID_ROLES)
    cr.add_argument("--action", default="")

    fr = sub.add_parser("freeze")
    fr.add_argument("--repo", required=True)
    fr.add_argument("--task-id", required=True)
    fr.add_argument("--checked-sha", required=True)

    ro = sub.add_parser("reopen")
    ro.add_argument("--repo", required=True)
    ro.add_argument("--task-id", required=True)
    ro.add_argument("--reason", required=True)

    cf = sub.add_parser("check-freeze")
    cf.add_argument("--repo", required=True)
    cf.add_argument("--task-id", required=True)
    cf.add_argument("--worktree", default=None)
    return p


def main(argv: List[str]) -> int:
    if argv[:1] == ["selfcheck"]:
        return _selfcheck()
    args = build_parser().parse_args(argv)
    if args.selfcheck:
        return _selfcheck()
    if not args.cmd:
        build_parser().print_usage(sys.stderr)
        return 2
    try:
        if args.cmd == "verify-diff":
            spec_txt = ""
            if args.raw_spec:
                if os.path.islink(args.raw_spec) or not os.path.isfile(args.raw_spec):
                    raise KernelError(f"raw-spec file not found or symlink: {args.raw_spec}", exit_code=2)
                spec_txt = pathlib.Path(args.raw_spec).read_text(encoding="utf-8", errors="replace")
            if args.raw_spec_text:
                spec_txt = (spec_txt + "\n" + args.raw_spec_text).strip()
            res = verify_diff(
                worktree=args.worktree,
                base=args.base,
                entry_preset=args.entry_preset,
                task_id=args.task_id,
                allow_patterns=args.allow or None,
                raw_spec=spec_txt,
                require_clean=args.require_clean,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                lenses_csv = ",".join(res["mandatory_lenses"]) or "none"
                print(
                    f"DIFF-GATE: tier={res['min_tier']} lenses={lenses_csv} "
                    f"risks={len(res['risk_signals'])} drift={len(res['intent_drift_signals'])} slop={len(res['slop_signals'])}"
                )
            return 1 if res.get("gate_refused") else 0

        if args.cmd == "verify-inherited":
            res = verify_inherited(args.repo, args.task_id, worktree=args.worktree)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"INHERITED: task={res['task_id']} action={res['recommended_action']} "
                    f"rounds={res['trajectory_summary']['rounds_used']} pivots={res['trajectory_summary']['pivot_count']}"
                )
            return 0

        if args.cmd == "check-role":
            check_role(args.require, args.action)
            print("OK")
            return 0

        if args.cmd == "freeze":
            set_freeze(args.repo, args.task_id, args.checked_sha)
            print(f"FROZEN: {args.task_id} at {args.checked_sha}")
            return 0

        if args.cmd == "reopen":
            reopen_freeze(args.repo, args.task_id, args.reason)
            print(f"REOPENED: {args.task_id}")
            return 0

        if args.cmd == "check-freeze":
            ok, msg = check_freeze(args.repo, args.task_id, worktree=args.worktree)
            print(msg)
            return 0 if ok else 1
    except KernelError as exc:
        print(f"gate-kernel: {exc}", file=sys.stderr)
        return exc.exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
