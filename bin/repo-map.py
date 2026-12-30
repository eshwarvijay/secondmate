#!/usr/bin/env python3
"""repo-map.py -- AST & signature codebase skeleton map with reference ranking.

Strips function/method bodies across Python, TypeScript/JavaScript, Go, Rust,
Bash, and Terraform; extracts exports, classes, functions, HTTP routes, and
imports; ranks files & symbols by cross-file reference frequency (boosting
`--focus` paths and their 1-hop neighbors); enforces a strict `--max-tokens`
cap (`ceil(utf8_bytes / 3)`); and optionally caches by git HEAD tree SHA under
`<git-common-dir>/secondmate-repomap/` with zero repository dirt.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ast
import hashlib
import json
import math
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import warnings
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

CACHE_FORMAT_VERSION = 1
MAX_FILE_BYTES = 512 * 1024
MAX_FILES_SCANNED = 2500

SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    "coverage",
    ".secondmate",
    ".tox",
})

SUPPORTED_EXTS = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".sh": "bash",
    ".bash": "bash",
    ".tf": "terraform",
}

GIT_ENV_UNSET = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{2,63}\b")

# Language regex extractors (single-line / bounded, zero catastrophic backtracking)
PY_FALLBACK_DEF_RE = re.compile(r"^([ \t]*)(async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)([^\n:]*):")
PY_ROUTE_DEC_RE = re.compile(r"""^\s*@([A-Za-z0-9_.]+)\.(get|post|put|patch|delete|route)\(\s*['"]([^'"]+)['"]""", re.IGNORECASE)

TS_IMPORT_RE = re.compile(r"""^\s*import\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]""")
TS_SIG_RE = re.compile(
    r"^\s*(export\s+(?:default\s+)?)?(?:declare\s+)?(async\s+function|function|class|interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*([^\n{=;]*)"
)
TS_EXPORT_CONST_RE = re.compile(r"^\s*export\s+(?:const|let)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::\s*([^=\n]+))?\s*=")
TS_ROUTE_RE = re.compile(r"""\b(?:app|router)\.(get|post|put|patch|delete)\(\s*['"]([^'"]+)['"]""", re.IGNORECASE)

GO_IMPORT_SINGLE_RE = re.compile(r'^\s*import\s+(?:[A-Za-z0-9_.]+\s+)?"([^"]+)"')
GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(struct|interface|[A-Za-z0-9_*.\[\]]+)")
GO_FUNC_RE = re.compile(r"^\s*func\s+(\([^)]+\)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*(\([^\n{]*)")
GO_ROUTE_RE = re.compile(r"""\b(?:HandleFunc|Get|Post|Put|Delete|Patch)\(\s*"([^"]+)"\s*,""")

RS_USE_RE = re.compile(r"^\s*(?:pub\s+)?use\s+([^;\n]+);")
RS_ITEM_RE = re.compile(r"^\s*(pub(?:\([^)]+\))?\s+)?(async\s+fn|fn|struct|enum|trait|type)\s+([A-Za-z_][A-Za-z0-9_]*)\s*([^\n{;]*)")

SH_FUNC_RE = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][A-Za-z0-9_-]*)\s*\(\s*\)\s*\{")
SH_FLAG_RE = re.compile(r"^\s*(--[A-Za-z0-9][A-Za-z0-9_-]*)(?:\|\s*--[A-Za-z0-9_-]+)*\s*\)")

TF_BLOCK_RE = re.compile(r'^\s*(resource|data|module|variable|output)\s+"([^"]+)"(?:\s+"([^"]+)")?')


def _clean_git_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_UNSET}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return int(math.ceil(len(text.encode("utf-8")) / 3.0))


def _validate_repo_root(repo_arg: str) -> pathlib.Path:
    if not repo_arg or "\x00" in repo_arg:
        raise ValueError("invalid --repo path")
    p = pathlib.Path(repo_arg)
    try:
        st = os.lstat(str(p))
    except OSError as exc:
        raise ValueError(f"--repo does not exist: {repo_arg} ({exc})") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"--repo must not be a symlink: {repo_arg}")
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"--repo is not a directory: {repo_arg}")
    return p.resolve()


def _normalize_focus_paths(focus_args: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for raw in focus_args:
        if not raw:
            continue
        if "\x00" in raw or raw.startswith("-"):
            raise ValueError(f"invalid --focus path: {raw!r}")
        norm = os.path.normpath(raw).replace("\\", "/").strip("/")
        if norm in ("", ".") or norm == ".." or norm.startswith("../"):
            raise ValueError(f"--focus path must be repo-relative inside --repo: {raw!r}")
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _safe_read_file(repo: pathlib.Path, rel_path: str) -> Optional[str]:
    parts = rel_path.split("/")
    cur = repo
    for part in parts[:-1]:
        cur = cur / part
        try:
            st_dir = os.lstat(str(cur))
        except OSError:
            return None
        if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
            return None
    target = cur / parts[-1]
    try:
        st = os.lstat(str(target))
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(target), flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size > MAX_FILE_BYTES:
            return None
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(MAX_FILE_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_FILE_BYTES or b"\x00" in data:
        return None
    return data.decode("utf-8", "replace")


def _git_metadata(repo: pathlib.Path) -> Tuple[Optional[str], Optional[pathlib.Path], Optional[List[str]], str]:
    cmd_base = ["git", "-C", str(repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
    env = _clean_git_env()
    try:
        ls_proc = subprocess.run([*cmd_base, "ls-files", "-z"], env=env, capture_output=True, text=False)
    except OSError:
        return None, None, None, ""
    if ls_proc.returncode != 0:
        return None, None, None, ""
    files = [
        p.decode("utf-8", "replace")
        for p in ls_proc.stdout.split(b"\x00")
        if p and not p.startswith(b"-")
    ]
    pref_proc = subprocess.run([*cmd_base, "rev-parse", "--show-prefix"], env=env, capture_output=True, text=True)
    subdir_prefix = pref_proc.stdout.strip() if pref_proc.returncode == 0 else ""

    tree_proc = subprocess.run([*cmd_base, "rev-parse", "--verify", "-q", "HEAD^{tree}"], env=env, capture_output=True, text=True)
    tree_sha = tree_proc.stdout.strip() if tree_proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", tree_proc.stdout.strip()) else None

    # Verify working tree matches HEAD before permitting tree-SHA cache reuse so dirty edits never serve stale cache!
    status_proc = subprocess.run([*cmd_base, "diff-index", "--quiet", "HEAD", "--"], env=env, capture_output=True, text=True)
    if status_proc.returncode != 0:
        tree_sha = None

    cd_proc = subprocess.run([*cmd_base, "rev-parse", "--git-common-dir"], env=env, capture_output=True, text=True)
    common_dir: Optional[pathlib.Path] = None
    if cd_proc.returncode == 0 and cd_proc.stdout.strip():
        raw_cd = pathlib.Path(cd_proc.stdout.strip())
        if not raw_cd.is_absolute():
            raw_cd = repo / raw_cd
        try:
            if not raw_cd.is_symlink():
                resolved_cd = raw_cd.resolve()
                if resolved_cd.is_dir():
                    common_dir = resolved_cd
        except OSError:
            common_dir = None
    return tree_sha, common_dir, files, subdir_prefix


def _discover_files(repo: pathlib.Path, git_files: Optional[List[str]]) -> List[Tuple[str, str]]:
    candidates: List[Tuple[str, str]] = []
    if git_files is not None:
        for rel in sorted(git_files):
            parts = rel.split("/")
            if any(seg in SKIP_DIRS for seg in parts[:-1]):
                continue
            ext = pathlib.Path(rel).suffix.lower()
            lang = SUPPORTED_EXTS.get(ext)
            if lang:
                candidates.append((rel, lang))
            if len(candidates) >= MAX_FILES_SCANNED:
                break
        return candidates

    for root, dirs, files in os.walk(str(repo), topdown=True, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not os.path.islink(os.path.join(root, d)))
        for fn in sorted(files):
            ext = pathlib.Path(fn).suffix.lower()
            lang = SUPPORTED_EXTS.get(ext)
            if not lang:
                continue
            full = pathlib.Path(root) / fn
            try:
                rel = full.relative_to(repo).as_posix()
            except ValueError:
                continue
            candidates.append((rel, lang))
            if len(candidates) >= MAX_FILES_SCANNED:
                return candidates
    return candidates


def _unparse_expr(node: Optional[ast.AST]) -> str:
    if node is None:
        return ""
    unparse_fn = getattr(ast, "unparse", None)
    if unparse_fn is not None:
        try:
            s = unparse_fn(node)
            return s if len(s) <= 80 else s[:77] + "..."
        except Exception:
            pass
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _unparse_expr(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Constant):
        return repr(node.value)
    return "..."


def _format_py_args(args: ast.arguments, drop_self: bool = False) -> str:
    parts: List[str] = []
    posonly = list(getattr(args, "posonlyargs", []))
    regular = list(args.args)
    all_pos = posonly + regular
    defaults = list(args.defaults)
    default_offset = len(all_pos) - len(defaults)
    for idx, a in enumerate(all_pos):
        if drop_self and idx == 0 and a.arg in ("self", "cls"):
            continue
        seg = a.arg
        if a.annotation is not None:
            ann = _unparse_expr(a.annotation)
            if ann:
                seg += f": {ann}"
        if idx >= default_offset:
            seg += "=..."
        parts.append(seg)
    if args.vararg is not None:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")
    for idx, kw in enumerate(args.kwonlyargs):
        seg = kw.arg
        if kw.annotation is not None:
            ann = _unparse_expr(kw.annotation)
            if ann:
                seg += f": {ann}"
        if idx < len(args.kw_defaults) and args.kw_defaults[idx] is not None:
            seg += "=..."
        parts.append(seg)
    if args.kwarg is not None:
        parts.append(f"**{args.kwarg.arg}")
    joined = ", ".join(parts)
    return joined if len(joined) <= 120 else joined[:117] + "..."


def _extract_python(source: str) -> Dict[str, Any]:
    symbols: List[str] = []
    signatures: List[str] = []
    imports: List[str] = []
    routes: List[str] = []
    for line in source.splitlines():
        m_rt = PY_ROUTE_DEC_RE.match(line)
        if m_rt:
            routes.append(f"{m_rt.group(2).upper()} {m_rt.group(3)}")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError:
        for line in source.splitlines():
            m = PY_FALLBACK_DEF_RE.match(line)
            if m and len(m.group(1)) <= 4:
                indent, kw, name, tail = m.groups()
                symbols.append(name)
                sig = f"{'  ' if indent else ''}{kw} {name}{tail.strip()}"
                signatures.append(sig[:160])
        return {"symbols": symbols, "signatures": signatures, "imports": imports, "routes": routes}

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = ("." * (node.level or 0)) + (node.module or "")
            if mod:
                imports.append(mod)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            ret = f" -> {_unparse_expr(node.returns)}" if node.returns is not None else ""
            symbols.append(node.name)
            signatures.append(f"{prefix} {node.name}({_format_py_args(node.args)}){ret}")
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(b for b in (_unparse_expr(x) for x in node.bases) if b)
            base_str = f"({bases})" if bases else ""
            symbols.append(node.name)
            signatures.append(f"class {node.name}{base_str}:")
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name.startswith("_") and item.name != "__init__":
                        continue
                    mprefix = "async def" if isinstance(item, ast.AsyncFunctionDef) else "def"
                    mret = f" -> {_unparse_expr(item.returns)}" if item.returns is not None else ""
                    symbols.append(item.name)
                    signatures.append(f"  {mprefix} {item.name}({_format_py_args(item.args, drop_self=True)}){mret}")
    return {"symbols": symbols, "signatures": signatures, "imports": imports, "routes": routes}


def _extract_ts_js(source: str) -> Dict[str, Any]:
    symbols: List[str] = []
    signatures: List[str] = []
    imports: List[str] = []
    routes: List[str] = []
    for line in source.splitlines():
        m_imp = TS_IMPORT_RE.match(line)
        if m_imp:
            imports.append(m_imp.group(1))
            continue
        m_sig = TS_SIG_RE.match(line)
        if m_sig:
            exp, kind, name, tail = m_sig.groups()
            exp_p = "export " if exp else ""
            tail_clean = re.sub(r"\s+", " ", tail.strip())[:110]
            symbols.append(name)
            signatures.append(f"{exp_p}{kind} {name}{tail_clean}".rstrip())
            continue
        m_const = TS_EXPORT_CONST_RE.match(line)
        if m_const:
            name, ann = m_const.groups()
            symbols.append(name)
            ann_s = f": {ann.strip()[:80]}" if ann else ""
            signatures.append(f"export const {name}{ann_s}")
        for m_rt in TS_ROUTE_RE.finditer(line):
            routes.append(f"{m_rt.group(1).upper()} {m_rt.group(2)}")
    return {"symbols": symbols, "signatures": signatures, "imports": imports, "routes": routes}


def _extract_go(source: str) -> Dict[str, Any]:
    symbols: List[str] = []
    signatures: List[str] = []
    imports: List[str] = []
    routes: List[str] = []
    in_import_block = False
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("import ("):
            in_import_block = True
            continue
        if in_import_block:
            if stripped == ")":
                in_import_block = False
                continue
            m_q = re.search(r'"([^"]+)"', stripped)
            if m_q:
                imports.append(m_q.group(1))
            continue
        m_imp = GO_IMPORT_SINGLE_RE.match(line)
        if m_imp:
            imports.append(m_imp.group(1))
            continue
        m_t = GO_TYPE_RE.match(line)
        if m_t:
            symbols.append(m_t.group(1))
            signatures.append(f"type {m_t.group(1)} {m_t.group(2)}")
            continue
        m_f = GO_FUNC_RE.match(line)
        if m_f:
            recv, name, rest = m_f.groups()
            symbols.append(name)
            recv_s = f"{recv.strip()} " if recv else ""
            signatures.append(f"func {recv_s}{name}{rest.strip()[:110]}")
        for m_rt in GO_ROUTE_RE.finditer(line):
            routes.append(f"ROUTE {m_rt.group(1)}")
    return {"symbols": symbols, "signatures": signatures, "imports": imports, "routes": routes}


def _extract_rust(source: str) -> Dict[str, Any]:
    symbols: List[str] = []
    signatures: List[str] = []
    imports: List[str] = []
    for line in source.splitlines():
        m_u = RS_USE_RE.match(line)
        if m_u:
            imports.append(m_u.group(1).strip())
            continue
        m_i = RS_ITEM_RE.match(line)
        if m_i:
            vis, kind, name, tail = m_i.groups()
            vis_s = f"{vis.strip()} " if vis else ""
            symbols.append(name)
            signatures.append(f"{vis_s}{kind} {name}{tail.strip()[:110]}".rstrip())
    return {"symbols": symbols, "signatures": signatures, "imports": imports, "routes": []}


def _extract_bash(source: str) -> Dict[str, Any]:
    symbols: List[str] = []
    signatures: List[str] = []
    flags: List[str] = []
    seen_flags: Set[str] = set()
    for line in source.splitlines():
        m_fn = SH_FUNC_RE.match(line)
        if m_fn:
            name = m_fn.group(1)
            symbols.append(name)
            signatures.append(f"{name}()")
            continue
        m_fl = SH_FLAG_RE.match(line)
        if m_fl:
            fl = m_fl.group(1)
            if fl not in seen_flags:
                seen_flags.add(fl)
                flags.append(fl)
    if flags:
        signatures.insert(0, "flags: " + " ".join(flags[:25]))
    return {"symbols": symbols, "signatures": signatures, "imports": [], "routes": []}


def _extract_terraform(source: str) -> Dict[str, Any]:
    symbols: List[str] = []
    signatures: List[str] = []
    for line in source.splitlines():
        m = TF_BLOCK_RE.match(line)
        if m:
            kind, t1, t2 = m.groups()
            label = f'{kind} "{t1}" "{t2}"' if t2 else f'{kind} "{t1}"'
            symbols.append(t2 or t1)
            signatures.append(label)
    return {"symbols": symbols, "signatures": signatures, "imports": [], "routes": []}


def _extract_file(lang: str, source: str) -> Dict[str, Any]:
    if lang == "python":
        return _extract_python(source)
    if lang in ("typescript", "javascript"):
        return _extract_ts_js(source)
    if lang == "go":
        return _extract_go(source)
    if lang == "rust":
        return _extract_rust(source)
    if lang == "bash":
        return _extract_bash(source)
    if lang == "terraform":
        return _extract_terraform(source)
    return {"symbols": [], "signatures": [], "imports": [], "routes": []}


def _resolve_import_candidates(rel_path: str, imp: str, known_paths: Set[str]) -> List[str]:
    out: List[str] = []
    base_dir = os.path.dirname(rel_path)
    cleaned = imp.strip()
    if cleaned.startswith("."):
        if "/" in cleaned:
            # JS/TS/Go slash-relative import (`./foo`, `../utils/helper`, `../../shared/types`)
            stem_norm = os.path.normpath(os.path.join(base_dir, cleaned)).replace("\\", "/")
        else:
            # Python dot-relative import (`from . import x`, `from ..utils import helper`)
            dots = len(cleaned) - len(cleaned.lstrip("."))
            rem = cleaned.lstrip(".").replace(".", "/")
            cur_dir = base_dir
            for _ in range(max(0, dots - 1)):
                cur_dir = os.path.dirname(cur_dir)
            stem_norm = os.path.normpath(os.path.join(cur_dir, rem)).replace("\\", "/")
        if stem_norm == ".." or stem_norm.startswith("../"):
            return []
        stem = stem_norm.lstrip("./")
        for suffix in ("", ".py", ".ts", ".tsx", ".js", "/__init__.py", "/index.ts", "/index.js"):
            cand = (stem + suffix).strip("/")
            if cand in known_paths:
                out.append(cand)
    else:
        mod_slash = cleaned.replace(".", "/")
        for suffix in ("", ".py", ".ts", ".tsx", ".js", "/__init__.py", "/index.ts"):
            cand = (mod_slash + suffix).strip("/")
            if cand in known_paths:
                out.append(cand)
            src_cand = ("src/" + cand).strip("/")
            if src_cand in known_paths:
                out.append(src_cand)
    return out


def _cache_read(common_dir: pathlib.Path, key: str) -> Optional[Dict[str, Any]]:
    cdir = common_dir / "secondmate-repomap"
    cfile = cdir / f"{key}.json"
    try:
        if cdir.is_symlink() or not cdir.is_dir():
            return None
        st = os.lstat(str(cfile))
        if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(cfile), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("cache_version") == CACHE_FORMAT_VERSION:
            return data
    except Exception:
        return None
    return None


def _cache_write(common_dir: pathlib.Path, key: str, payload: Dict[str, Any]) -> None:
    cdir = common_dir / "secondmate-repomap"
    try:
        if cdir.exists():
            if cdir.is_symlink() or not cdir.is_dir():
                return
        else:
            cdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        cfile = cdir / f"{key}.json"
        if cfile.is_symlink():
            return
        fd, tmp = tempfile.mkstemp(dir=str(cdir), prefix=".repomap.", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, sort_keys=True)
            os.replace(tmp, str(cfile))
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except OSError:
        return


def build_repo_map(
    repo: pathlib.Path,
    focus_paths: Optional[Sequence[str]] = None,
    max_tokens: int = 4000,
    use_cache: bool = False,
) -> Dict[str, Any]:
    if type(max_tokens) is not int or max_tokens < 64 or max_tokens > 200000:
        raise ValueError("--max-tokens must be an integer in 64..200000")

    focus_norm = _normalize_focus_paths(focus_paths or [])
    tree_sha, common_dir, git_files, subdir_prefix = _git_metadata(repo)
    cache_key: Optional[str] = None
    if use_cache and tree_sha and common_dir is not None:
        raw_key = json.dumps(
            {"v": CACHE_FORMAT_VERSION, "tree": tree_sha, "prefix": subdir_prefix, "focus": focus_norm, "max_tokens": max_tokens},
            sort_keys=True,
        )
        cache_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]
        cached = _cache_read(common_dir, cache_key)
        if cached is not None:
            cached["cache_hit"] = True
            return cached

    discovered = _discover_files(repo, git_files)
    known_paths = {rel for rel, _ in discovered}
    parsed_files: Dict[str, Dict[str, Any]] = {}
    file_ident_sets: Dict[str, Set[str]] = {}

    for rel, lang in discovered:
        src = _safe_read_file(repo, rel)
        if src is None:
            continue
        info = _extract_file(lang, src)
        info["language"] = lang
        parsed_files[rel] = info
        file_ident_sets[rel] = set(IDENT_RE.findall(src))

    # Build cross-file symbol reference counts & 1-hop import neighborhood
    ident_df: Dict[str, int] = {}
    for idents in file_ident_sets.values():
        for tok in idents:
            ident_df[tok] = ident_df.get(tok, 0) + 1

    neighbors_of: Dict[str, Set[str]] = {rel: set() for rel in parsed_files}
    for rel, info in parsed_files.items():
        for imp in info.get("imports", []):
            for target in _resolve_import_candidates(rel, imp, known_paths):
                if target in parsed_files and target != rel:
                    neighbors_of[rel].add(target)
                    neighbors_of[target].add(rel)

    focus_matched: Set[str] = set()
    for rel in parsed_files:
        for fp in focus_norm:
            if rel == fp or rel.startswith(fp + "/"):
                focus_matched.add(rel)
    focus_neighbors: Set[str] = set()
    for f_rel in focus_matched:
        focus_neighbors.update(neighbors_of.get(f_rel, set()))
    focus_neighbors -= focus_matched

    ranked_entries: List[Dict[str, Any]] = []
    for rel, info in parsed_files.items():
        syms = info.get("symbols", [])
        cross_refs = 0
        for s in set(syms):
            if len(s) >= 3:
                cross_refs += max(0, ident_df.get(s, 0) - 1)
        deg = len(neighbors_of.get(rel, set()))
        score = float(cross_refs * 3 + deg * 5 + min(len(info.get("signatures", [])), 20) + len(info.get("routes", [])) * 4)
        if rel in focus_matched:
            score += 10000.0
        elif rel in focus_neighbors:
            score += 1500.0
        ranked_entries.append({
            "path": rel,
            "language": info["language"],
            "score": round(score, 2),
            "cross_file_refs": cross_refs,
            "routes": info.get("routes", []),
            "imports": info.get("imports", [])[:12],
            "signatures": info.get("signatures", []),
            "focus": rel in focus_matched,
        })

    ranked_entries.sort(key=lambda e: (-e["score"], e["path"].count("/"), e["path"]))

    # Render strictly within --max-tokens (ceil(utf8_bytes / 3))
    max_bytes = max_tokens * 3
    header = "# Repository Skeleton Map (bodies omitted)\n"
    if len(header.encode("utf-8")) > max_bytes:
        header = header[:max_bytes]

    lines_acc: List[str] = [header.rstrip("\n")]
    used_bytes = len(header.encode("utf-8"))
    included_files: List[Dict[str, Any]] = []
    truncated_files = 0

    for entry in ranked_entries:
        sigs = entry["signatures"]
        routes = entry["routes"]
        if not sigs and not routes:
            continue
        file_hdr = f"\n## {entry['path']}" + (" [FOCUS]" if entry["focus"] else "")
        cand_lines = [file_hdr]
        for rt in routes[:10]:
            cand_lines.append(f"  route: {rt}")
        for sg in sigs[:40]:
            cand_lines.append(f"  {sg}")

        # Add line-by-line until budget reached
        accepted_for_file: List[str] = []
        for idx, cl in enumerate(cand_lines):
            b_len = len((cl + "\n").encode("utf-8"))
            if used_bytes + b_len > max_bytes:
                if idx <= 1:
                    accepted_for_file = []
                break
            accepted_for_file.append(cl)
            used_bytes += b_len

        if len(accepted_for_file) >= 2:
            lines_acc.extend(accepted_for_file)
            included_files.append({
                "path": entry["path"],
                "language": entry["language"],
                "score": entry["score"],
                "cross_file_refs": entry["cross_file_refs"],
                "focus": entry["focus"],
                "routes": routes[:10],
                "signatures": [ln[2:] for ln in accepted_for_file[1:] if not ln.startswith("  route: ")],
            })
        else:
            truncated_files += 1

    rendered = "\n".join(lines_acc) + "\n"
    while _estimate_tokens(rendered) > max_tokens and lines_acc:
        lines_acc.pop()
        rendered = ("\n".join(lines_acc) + "\n") if lines_acc else ""

    result: Dict[str, Any] = {
        "cache_version": CACHE_FORMAT_VERSION,
        "cache_hit": False,
        "tree_sha": tree_sha,
        "max_tokens": max_tokens,
        "estimated_tokens": _estimate_tokens(rendered),
        "scanned_files": len(parsed_files),
        "included_files": len(included_files),
        "omitted_files": truncated_files,
        "files": included_files,
        "rendered": rendered,
    }
    if use_cache and cache_key and common_dir is not None:
        _cache_write(common_dir, cache_key, result)
    return result


def _run_selfcheck() -> int:
    tmp = tempfile.mkdtemp(prefix="sm-repo-map-")
    try:
        repo = pathlib.Path(tmp) / "repo"
        repo.mkdir(mode=0o700)
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, env=_clean_git_env())

        (repo / "core.py").write_text(
            "class TokenVerifier:\n"
            "    def verify_token(self, raw: str) -> bool:\n"
            "        secret_body_marker = 'BODY_MUST_NOT_APPEAR'\n"
            "        return bool(raw)\n",
            encoding="utf-8",
        )
        (repo / "api.py").write_text(
            "from core import TokenVerifier\n"
            "@app.post('/v1/login')\n"
            "async def login_endpoint(token: str) -> dict:\n"
            "    v = TokenVerifier()\n"
            "    return {'ok': v.verify_token(token)}\n",
            encoding="utf-8",
        )
        (repo / "client.ts").write_text(
            "export interface LoginResponse { ok: boolean; }\n"
            "export async function callLogin(tok: string): Promise<LoginResponse> {\n"
            "  const hiddenTsBody = 'TS_BODY_SECRET';\n"
            "  return { ok: true };\n"
            "}\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=_clean_git_env())

        res = build_repo_map(repo, focus_paths=["client.ts"], max_tokens=400, use_cache=True)
        assert res["estimated_tokens"] <= 400, f"exceeded token budget: {res['estimated_tokens']}"
        assert res["cache_hit"] is False
        assert "BODY_MUST_NOT_APPEAR" not in res["rendered"], "function body leaked into skeleton"
        assert "TS_BODY_SECRET" not in res["rendered"], "TS function body leaked into skeleton"
        assert "TokenVerifier" in res["rendered"], "missing Python class signature"
        assert "POST /v1/login" in res["rendered"], "missing extracted HTTP route"
        assert res["files"][0]["path"] == "client.ts", f"--focus file did not rank first: {res['files']}"

        # Second call hits tree-SHA cache cleanly with zero git dirt
        res2 = build_repo_map(repo, focus_paths=["client.ts"], max_tokens=400, use_cache=True)
        assert res2["cache_hit"] is True, "expected tree-SHA cache hit"
        st_proc = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain=v1", "--ignored"],
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        assert st_proc.stdout == "", f"--cache dirtied working tree: {st_proc.stdout!r}"

        # Tight cap check
        res_small = build_repo_map(repo, max_tokens=80, use_cache=False)
        assert res_small["estimated_tokens"] <= 80, f"cap violated: {res_small['estimated_tokens']}"
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)

    print("OK (repo-map selfcheck)")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv in (["--selfcheck"], ["selfcheck"]):
        return _run_selfcheck()

    parser = argparse.ArgumentParser(
        description="Generate a token-bounded AST/signature codebase skeleton map."
    )
    parser.add_argument("--repo", default=".", help="Target repository root (default: .)")
    parser.add_argument("--focus", nargs="*", default=[], help="Repo-relative files or directories to boost")
    parser.add_argument("--max-tokens", type=int, default=4000, help="Hard token cap using ceil(bytes/3) (default: 4000)")
    parser.add_argument("--cache", action="store_true", help="Cache by git HEAD tree SHA under <git-common-dir>/secondmate-repomap/")
    parser.add_argument("--json", action="store_true", help="Emit JSON metadata + skeleton instead of plain markdown")
    parser.add_argument("--selfcheck", action="store_true", help="Run built-in hermetic selfcheck")
    args = parser.parse_args(raw_argv)

    if args.selfcheck:
        return _run_selfcheck()

    try:
        repo = _validate_repo_root(args.repo)
        res = build_repo_map(
            repo=repo,
            focus_paths=args.focus,
            max_tokens=args.max_tokens,
            use_cache=args.cache,
        )
    except ValueError as exc:
        print(f"repo-map: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        sys.stdout.write(res["rendered"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
