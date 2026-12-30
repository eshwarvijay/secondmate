#!/usr/bin/env python3
"""contract-diff.py -- breaking vs additive API, schema & CLI contract diff.

Reads blobs strictly via hardened `git` (`base` vs `head`, zero working-tree
execution or symlink traversal) and classifies structural changes across:
  1. OpenAPI / Swagger JSON specs (`openapi.json`, `swagger.json`, `*.openapi.json`)
  2. Exported Python contracts (`ast`: Pydantic `BaseModel`, `@dataclass`, `TypedDict`,
     public functions/methods, and `argparse` CLI flags)
  3. Exported TypeScript contracts (`export interface`, `export type`, `export function`)
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ast
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import warnings
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

MAX_BLOB_BYTES = 5 * 1024 * 1024
GIT_ENV_UNSET = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "options", "head"})
PY_TEST_PATH_RE = re.compile(r"(^|/)(tests?|evals)/|(^|/)test_[^/]+\.py$|_test\.py$")
TS_TEST_PATH_RE = re.compile(r"(^|/)(tests?|__tests__)/|\.(test|spec)\.(ts|tsx|d\.ts)$")

TS_EXPORT_FUNC_HEAD_RE = re.compile(
    r"^[ \t]*export\s+(?:declare\s+)?(async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.MULTILINE,
)
TS_EXPORT_IFACE_HEAD_RE = re.compile(
    r"\bexport\s+(?:declare\s+)?interface\s+([A-Za-z_$][A-Za-z0-9_$]*)",
)
TS_EXPORT_TYPE_HEAD_RE = re.compile(
    r"\bexport\s+(?:declare\s+)?type\s+([A-Za-z_$][A-Za-z0-9_$]*)",
)
TS_FIELD_RE = re.compile(r"^\s*(?:readonly\s+)?([A-Za-z_$][A-Za-z0-9_$]*)(\?)?\s*:\s*(.+)$")


def _clean_git_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_UNSET}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LITERAL_PATHSPECS"] = "1"
    env["LC_ALL"] = "C"
    return env


def _strict_json_loads(raw: str) -> Any:
    def _bad_const(val: str) -> Any:
        raise ValueError(f"non-standard JSON constant {val!r} refused")

    return json.loads(raw, parse_constant=_bad_const)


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


def _validate_git_ref(ref: str, flag: str) -> str:
    if not ref or "\x00" in ref or "\n" in ref or "\r" in ref:
        raise ValueError(f"invalid {flag}")
    if ref.startswith("-"):
        raise ValueError(f"invalid {flag} {ref!r}: must not start with '-'")
    if ".." in ref or "@{" in ref:
        raise ValueError(f"invalid {flag} {ref!r}: pass a single commit-ish")
    return ref


def _validate_rel_paths(paths: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for raw in paths:
        if not raw:
            continue
        if "\x00" in raw or raw.startswith("-") or raw.startswith(":"):
            raise ValueError(f"invalid path {raw!r} (leading '-' or ':' pathspec magic refused)")
        norm = os.path.normpath(raw).replace("\\", "/")
        if norm.startswith("../") or norm == ".." or norm.startswith("/"):
            raise ValueError(f"path must be repo-relative: {raw!r}")
        if norm != "." and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _run_git(repo: pathlib.Path, args: Sequence[str], binary: bool = False) -> subprocess.CompletedProcess:
    cmd = ["git", "-C", str(repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args]
    return subprocess.run(cmd, env=_clean_git_env(), capture_output=True, text=not binary)


def _read_git_blob(repo: pathlib.Path, commit_sha: str, rel_path: str) -> Optional[str]:
    spec = f"{commit_sha}:{rel_path}"
    t_proc = _run_git(repo, ["cat-file", "-t", spec])
    if t_proc.returncode != 0 or t_proc.stdout.strip() != "blob":
        return None
    s_proc = _run_git(repo, ["cat-file", "-s", spec])
    if s_proc.returncode != 0:
        return None
    try:
        size = int(s_proc.stdout.strip())
    except ValueError:
        return None
    if size > MAX_BLOB_BYTES:
        return None
    p_proc = _run_git(repo, ["cat-file", "-p", spec], binary=True)
    if p_proc.returncode != 0 or b"\x00" in p_proc.stdout:
        return None
    return p_proc.stdout.decode("utf-8", "replace")


def _resolve_local_ref(doc: Dict[str, Any], node: Any, seen: Optional[Set[str]] = None) -> Dict[str, Any]:
    if not isinstance(node, dict):
        return {}
    ref = node.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return node
    visited = set() if seen is None else set(seen)
    if ref in visited or len(visited) >= 16:
        return {}
    visited.add(ref)
    cur: Any = doc
    for part in ref[2:].split("/"):
        part_unesc = part.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict) and part_unesc in cur:
            cur = cur[part_unesc]
        else:
            return {}
    return _resolve_local_ref(doc, cur, visited)


def _is_openapi_file(rel_path: str, text: Optional[str]) -> bool:
    low = rel_path.lower()
    if not low.endswith(".json"):
        return False
    base = os.path.basename(low)
    if base in ("openapi.json", "swagger.json") or base.endswith((".openapi.json", ".swagger.json")):
        return True
    if text and ("\"openapi\"" in text[:4096] or "\"swagger\"" in text[:4096]):
        return True
    return False


def _diff_openapi_schema_props(
    base_doc: Dict[str, Any],
    head_doc: Dict[str, Any],
    base_schema: Dict[str, Any],
    head_schema: Dict[str, Any],
    file_path: str,
    symbol_prefix: str,
    direction: str,  # "request" | "response"
    changes: List[Dict[str, Any]],
) -> None:
    b_res = _resolve_local_ref(base_doc, base_schema)
    h_res = _resolve_local_ref(head_doc, head_schema)
    b_props = b_res.get("properties") if isinstance(b_res.get("properties"), dict) else {}
    h_props = h_res.get("properties") if isinstance(h_res.get("properties"), dict) else {}
    b_req = set(x for x in (b_res.get("required") or []) if isinstance(x, str))
    h_req = set(x for x in (h_res.get("required") or []) if isinstance(x, str))

    for prop in sorted(set(b_props.keys()) | set(h_props.keys())):
        sym = f"{symbol_prefix}.{prop}"
        if prop in b_props and prop not in h_props:
            changes.append({
                "classification": "BREAKING",
                "kind": f"{direction}_property_removed",
                "file": file_path,
                "symbol": sym,
                "detail": f"Removed {direction} property '{prop}'.",
            })
            continue
        if prop not in b_props and prop in h_props:
            is_req = prop in h_req
            if direction == "request" and is_req:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "request_property_required_added",
                    "file": file_path,
                    "symbol": sym,
                    "detail": f"Added newly required request property '{prop}'.",
                })
            else:
                changes.append({
                    "classification": "ADDITIVE",
                    "kind": f"{direction}_property_added",
                    "file": file_path,
                    "symbol": sym,
                    "detail": f"Added {direction} property '{prop}'.",
                })
            continue

        bp = _resolve_local_ref(base_doc, b_props[prop])
        hp = _resolve_local_ref(head_doc, h_props[prop])
        if direction == "request" and (prop not in b_req) and (prop in h_req):
            changes.append({
                "classification": "BREAKING",
                "kind": "request_property_became_required",
                "file": file_path,
                "symbol": sym,
                "detail": f"Request property '{prop}' changed from optional to required.",
            })
        if direction == "response" and (prop in b_req) and (prop not in h_req):
            changes.append({
                "classification": "BREAKING",
                "kind": "response_property_became_optional",
                "file": file_path,
                "symbol": sym,
                "detail": f"Response property '{prop}' is no longer guaranteed required.",
            })
        b_type = bp.get("type")
        h_type = hp.get("type")
        if b_type is not None and h_type is not None and b_type != h_type:
            if not (b_type == "integer" and h_type == "number" and direction == "request"):
                changes.append({
                    "classification": "BREAKING",
                    "kind": f"{direction}_property_type_changed",
                    "file": file_path,
                    "symbol": sym,
                    "detail": f"Property '{prop}' type changed from {b_type!r} to {h_type!r}.",
                })
        b_enum = bp.get("enum")
        h_enum = hp.get("enum")
        if isinstance(b_enum, list) and isinstance(h_enum, list):
            def _enum_contains(seq: List[Any], item: Any) -> bool:
                return any(type(x) is type(item) and x == item for x in seq)

            removed_vals = [v for v in b_enum if not _enum_contains(h_enum, v)]
            added_vals = [v for v in h_enum if not _enum_contains(b_enum, v)]
            if direction == "request" and removed_vals:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "request_enum_narrowed",
                    "file": file_path,
                    "symbol": sym,
                    "detail": f"Request enum narrowed; removed values: {removed_vals!r}.",
                })
            elif direction == "request" and added_vals:
                changes.append({
                    "classification": "ADDITIVE",
                    "kind": "request_enum_widened",
                    "file": file_path,
                    "symbol": sym,
                    "detail": f"Request enum widened with values: {added_vals!r}.",
                })
            elif direction == "response" and (removed_vals or added_vals):
                changes.append({
                    "classification": "BREAKING" if added_vals else "ADDITIVE",
                    "kind": "response_enum_changed",
                    "file": file_path,
                    "symbol": sym,
                    "detail": f"Response enum changed (added={added_vals!r}, removed={removed_vals!r}).",
                })


def _extract_op_request_schema(doc: Dict[str, Any], op: Dict[str, Any]) -> Dict[str, Any]:
    rb = _resolve_local_ref(doc, op.get("requestBody") or {})
    content = rb.get("content") if isinstance(rb, dict) else None
    if isinstance(content, dict):
        for mime in ("application/json", "*/*"):
            if mime in content and isinstance(content[mime], dict):
                return _resolve_local_ref(doc, content[mime].get("schema") or {})
    return {}


def _extract_op_response_schema(doc: Dict[str, Any], op: Dict[str, Any]) -> Dict[str, Any]:
    resps = op.get("responses")
    if not isinstance(resps, dict):
        return {}
    for code in ("200", "201", "2XX", "default"):
        if code in resps:
            r_obj = _resolve_local_ref(doc, resps[code])
            content = r_obj.get("content") if isinstance(r_obj, dict) else None
            if isinstance(content, dict) and "application/json" in content and isinstance(content["application/json"], dict):
                return _resolve_local_ref(doc, content["application/json"].get("schema") or {})
            if isinstance(r_obj.get("schema"), dict):
                return _resolve_local_ref(doc, r_obj["schema"])
    return {}


def _diff_openapi(
    rel_path: str, base_text: Optional[str], head_text: Optional[str], changes: List[Dict[str, Any]], parse_errors: List[Dict[str, str]]
) -> None:
    try:
        b_doc = _strict_json_loads(base_text) if base_text is not None else {}
        h_doc = _strict_json_loads(head_text) if head_text is not None else {}
    except ValueError as exc:
        parse_errors.append({"file": rel_path, "error": f"OpenAPI JSON parse error: {exc}"})
        changes.append({
            "classification": "BREAKING",
            "kind": "invalid_openapi_json",
            "file": rel_path,
            "symbol": rel_path,
            "detail": f"Invalid OpenAPI JSON: {exc}",
        })
        return

    if not isinstance(b_doc, dict) or not isinstance(h_doc, dict):
        return
    if base_text is not None and "openapi" not in b_doc and "swagger" not in b_doc:
        if head_text is not None and "openapi" not in h_doc and "swagger" not in h_doc:
            return

    b_paths = b_doc.get("paths") if isinstance(b_doc.get("paths"), dict) else {}
    h_paths = h_doc.get("paths") if isinstance(h_doc.get("paths"), dict) else {}

    for route in sorted(set(b_paths.keys()) | set(h_paths.keys())):
        if route in b_paths and route not in h_paths:
            changes.append({
                "classification": "BREAKING",
                "kind": "endpoint_removed",
                "file": rel_path,
                "symbol": route,
                "detail": f"Removed OpenAPI path '{route}'.",
            })
            continue
        if route not in b_paths and route in h_paths:
            changes.append({
                "classification": "ADDITIVE",
                "kind": "endpoint_added",
                "file": rel_path,
                "symbol": route,
                "detail": f"Added OpenAPI path '{route}'.",
            })
            continue

        b_item = b_paths[route] if isinstance(b_paths[route], dict) else {}
        h_item = h_paths[route] if isinstance(h_paths[route], dict) else {}
        b_methods = {m.lower(): v for m, v in b_item.items() if m.lower() in HTTP_METHODS and isinstance(v, dict)}
        h_methods = {m.lower(): v for m, v in h_item.items() if m.lower() in HTTP_METHODS and isinstance(v, dict)}

        for m in sorted(set(b_methods.keys()) | set(h_methods.keys())):
            op_sym = f"{m.upper()} {route}"
            if m in b_methods and m not in h_methods:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "method_removed",
                    "file": rel_path,
                    "symbol": op_sym,
                    "detail": f"Removed HTTP method {op_sym}.",
                })
                continue
            if m not in b_methods and m in h_methods:
                changes.append({
                    "classification": "ADDITIVE",
                    "kind": "method_added",
                    "file": rel_path,
                    "symbol": op_sym,
                    "detail": f"Added HTTP method {op_sym}.",
                })
                continue

            b_op = b_methods[m]
            h_op = h_methods[m]
            b_params = {
                (p_r.get("in", ""), p_r.get("name", "")): p_r
                for p in (b_item.get("parameters") or []) + (b_op.get("parameters") or [])
                for p_r in [_resolve_local_ref(b_doc, p)]
                if isinstance(p_r, dict) and p_r.get("name")
            }
            h_params = {
                (p_r.get("in", ""), p_r.get("name", "")): p_r
                for p in (h_item.get("parameters") or []) + (h_op.get("parameters") or [])
                for p_r in [_resolve_local_ref(h_doc, p)]
                if isinstance(p_r, dict) and p_r.get("name")
            }
            for pk in sorted(set(b_params.keys()) | set(h_params.keys())):
                loc, pname = pk
                psym = f"{op_sym} param:{loc}:{pname}"
                if pk in b_params and pk not in h_params:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "request_param_removed",
                        "file": rel_path,
                        "symbol": psym,
                        "detail": f"Removed parameter '{pname}' ({loc}) on {op_sym}.",
                    })
                elif pk not in b_params and pk in h_params:
                    req = bool(h_params[pk].get("required"))
                    changes.append({
                        "classification": "BREAKING" if req else "ADDITIVE",
                        "kind": "request_param_required_added" if req else "request_param_optional_added",
                        "file": rel_path,
                        "symbol": psym,
                        "detail": f"Added {'required' if req else 'optional'} parameter '{pname}' ({loc}) on {op_sym}.",
                    })
                else:
                    if not bool(b_params[pk].get("required")) and bool(h_params[pk].get("required")):
                        changes.append({
                            "classification": "BREAKING",
                            "kind": "request_param_became_required",
                            "file": rel_path,
                            "symbol": psym,
                            "detail": f"Parameter '{pname}' ({loc}) on {op_sym} became required.",
                        })

            _diff_openapi_schema_props(
                b_doc, h_doc, _extract_op_request_schema(b_doc, b_op), _extract_op_request_schema(h_doc, h_op),
                rel_path, f"{op_sym}:req", "request", changes
            )
            _diff_openapi_schema_props(
                b_doc, h_doc, _extract_op_response_schema(b_doc, b_op), _extract_op_response_schema(h_doc, h_op),
                rel_path, f"{op_sym}:resp", "response", changes
            )


def _expr_str(node: Optional[ast.AST]) -> str:
    if node is None:
        return ""
    unparse_fn = getattr(ast, "unparse", None)
    if unparse_fn is not None:
        try:
            return unparse_fn(node)
        except Exception:
            pass
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Constant):
        return repr(node.value)
    return "<expr>"


def _extract_py_func_contract(fn: ast.AST, drop_self: bool = False) -> Dict[str, Any]:
    assert isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
    args = fn.args
    posonly = list(getattr(args, "posonlyargs", []))
    regular = list(args.args)
    all_pos = posonly + regular
    defaults = list(args.defaults)
    def_offset = len(all_pos) - len(defaults)
    pos_params: List[Tuple[str, bool, str]] = []
    for idx, a in enumerate(all_pos):
        if drop_self and idx == 0 and a.arg in ("self", "cls"):
            continue
        p_kind = "posonly" if idx < len(posonly) else "pos_or_kw"
        pos_params.append((a.arg, idx < def_offset, p_kind))
    kw_params: Dict[str, bool] = {}
    for idx, kw in enumerate(args.kwonlyargs):
        has_def = idx < len(args.kw_defaults) and args.kw_defaults[idx] is not None
        kw_params[kw.arg] = not has_def
    return {
        "async": isinstance(fn, ast.AsyncFunctionDef),
        "pos_params": pos_params,
        "kw_params": kw_params,
        "has_vararg": args.vararg is not None,
        "has_kwarg": args.kwarg is not None,
    }


def _class_default_fields_required(cls: ast.ClassDef) -> bool:
    for base in cls.bases:
        if "TypedDict" in _expr_str(base):
            for kw in getattr(cls, "keywords", []):
                if kw.arg == "total" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                    return False
    return True


def _is_field_required(val: Optional[ast.AST], ann_s: str, default_required: bool) -> bool:
    if re.search(r"\bNotRequired\b", ann_s):
        return False
    if re.search(r"\bRequired\b", ann_s):
        return True
    if val is None:
        return default_required
    if isinstance(val, ast.Constant) and val.value is Ellipsis:
        return True
    if isinstance(val, ast.Call):
        callee = _expr_str(val.func)
        if callee.endswith(("Field", "field")):
            if val.args:
                a0 = val.args[0]
                return isinstance(a0, ast.Constant) and a0.value is Ellipsis
            for kw in val.keywords:
                if kw.arg == "default":
                    return isinstance(kw.value, ast.Constant) and kw.value.value is Ellipsis
                if kw.arg == "default_factory":
                    return False
            # `Field(gt=0)` / `Field(min_length=1)` / `field()` with no default -> required!
            return True
    return False
def _is_model_or_dataclass(cls: ast.ClassDef) -> bool:
    for dec in cls.decorator_list:
        d_s = _expr_str(dec)
        if "dataclass" in d_s:
            return True
    for base in cls.bases:
        b_s = _expr_str(base)
        if any(tok in b_s for tok in ("BaseModel", "TypedDict", "NamedTuple")):
            return True
    return False


def _walk_scope_stmts(nodes: Sequence[ast.stmt]) -> List[ast.stmt]:
    """Flatten statements in source order across `If`/`For`/`While`/`With`/`Try`/`TryStar`/`Match` without entering nested defs."""
    try_types: Tuple[Any, ...] = (ast.Try, getattr(ast, "TryStar", ast.Try))
    out: List[ast.stmt] = []
    for stmt in nodes:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        out.append(stmt)
        if isinstance(stmt, ast.If):
            out.extend(_walk_scope_stmts(stmt.body))
            out.extend(_walk_scope_stmts(stmt.orelse))
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            out.extend(_walk_scope_stmts(stmt.body))
            out.extend(_walk_scope_stmts(stmt.orelse))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            out.extend(_walk_scope_stmts(stmt.body))
        elif isinstance(stmt, try_types):
            out.extend(_walk_scope_stmts(stmt.body))  # type: ignore[attr-defined]
            for h in stmt.handlers:  # type: ignore[attr-defined]
                out.extend(_walk_scope_stmts(h.body))
            out.extend(_walk_scope_stmts(stmt.orelse))  # type: ignore[attr-defined]
            out.extend(_walk_scope_stmts(stmt.finalbody))  # type: ignore[attr-defined]
        else:
            cases = getattr(stmt, "cases", None)
            if isinstance(cases, list):
                for c in cases:
                    c_body = getattr(c, "body", None)
                    if isinstance(c_body, list):
                        out.extend(_walk_scope_stmts(c_body))
    return out


def _iter_stmt_own_nodes(stmt: ast.stmt) -> List[ast.AST]:
    """Walk AST nodes belonging directly to `stmt` without re-descending into child statement suites."""
    try_types: Tuple[Any, ...] = (ast.Try, getattr(ast, "TryStar", ast.Try))
    compound_roots: List[ast.AST] = []
    if isinstance(stmt, ast.If):
        compound_roots.append(stmt.test)
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        compound_roots.extend([stmt.target, stmt.iter])
    elif isinstance(stmt, ast.While):
        compound_roots.append(stmt.test)
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        compound_roots.extend(stmt.items)
    elif isinstance(stmt, try_types):
        return []
    elif getattr(stmt, "cases", None) is not None:
        subj = getattr(stmt, "subject", None)
        if isinstance(subj, ast.AST):
            compound_roots.append(subj)
    else:
        compound_roots.append(stmt)

    own: List[ast.AST] = []
    for root in compound_roots:
        for node in ast.walk(root):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            own.append(node)
    return own


def _extract_cli_flags_from_scope(nodes: Sequence[ast.stmt], cli_flags: Dict[str, Dict[str, Any]], subcommands: Set[str]) -> None:
    var_to_subcmd: Dict[str, str] = {}
    for stmt in _walk_scope_stmts(nodes):
        # Track `sub_parser_var = sub.add_parser("name")` (both Assign and AnnAssign)
        assign_target: Optional[str] = None
        assign_val: Optional[ast.AST] = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            assign_target = stmt.targets[0].id
            assign_val = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            assign_target = stmt.target.id
            assign_val = stmt.value
        if (
            assign_target is not None
            and isinstance(assign_val, ast.Call)
            and isinstance(assign_val.func, ast.Attribute)
            and assign_val.func.attr == "add_parser"
            and assign_val.args
            and isinstance(assign_val.args[0], ast.Constant)
            and isinstance(assign_val.args[0].value, str)
        ):
            sc_name = assign_val.args[0].value
            var_to_subcmd[assign_target] = sc_name
            subcommands.add(sc_name)

        for node in _iter_stmt_own_nodes(stmt):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_parser"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                subcommands.add(node.args[0].value)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument":
                opt_flags = [
                    a.value
                    for a in node.args
                    if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.startswith("--")
                ]
                if not opt_flags:
                    continue
                primary = opt_flags[0]
                sub_prefix = ""
                recv = node.func.value
                if isinstance(recv, ast.Name) and recv.id in var_to_subcmd:
                    sub_prefix = f"{var_to_subcmd[recv.id]} "
                elif (
                    isinstance(recv, ast.Call)
                    and isinstance(recv.func, ast.Attribute)
                    and recv.func.attr == "add_parser"
                    and recv.args
                    and isinstance(recv.args[0], ast.Constant)
                    and isinstance(recv.args[0].value, str)
                ):
                    sub_prefix = f"{recv.args[0].value} "
                    subcommands.add(recv.args[0].value)

                req = False
                choices: Optional[List[Any]] = None
                for kw in node.keywords:
                    if kw.arg == "required" and isinstance(kw.value, ast.Constant):
                        req = bool(kw.value.value)
                    elif kw.arg == "choices" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                        vals = [el.value for el in kw.value.elts if isinstance(el, ast.Constant)]
                        choices = vals
                flag_key = f"{sub_prefix}{primary}"
                cli_flags[flag_key] = {
                    "required": req,
                    "choices": choices,
                    "aliases": opt_flags,
                    "subcommand": sub_prefix.strip() or None,
                }


def _extract_python_contracts(
    rel_path: str, source: Optional[str], parse_errors: List[Dict[str, str]]
) -> Optional[Dict[str, Any]]:
    if source is None:
        return {"functions": {}, "models": {}, "classes": set(), "cli_flags": {}, "subcommands": set()}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError as exc:
        parse_errors.append({"file": rel_path, "error": f"Python AST SyntaxError at line {exc.lineno}: {exc.msg}"})
        return None

    functions: Dict[str, Dict[str, Any]] = {}
    models: Dict[str, Dict[str, Dict[str, Any]]] = {}
    classes: Set[str] = set()
    cli_flags: Dict[str, Dict[str, Any]] = {}
    subcommands: Set[str] = set()

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                functions[node.name] = _extract_py_func_contract(node, drop_self=False)
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            classes.add(node.name)
            if _is_model_or_dataclass(node):
                default_req = _class_default_fields_required(node)
                fields: Dict[str, Dict[str, Any]] = {}
                for item in node.body:
                    if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        fname = item.target.id
                        if fname.startswith("_"):
                            continue
                        ann_s = _expr_str(item.annotation)
                        required = _is_field_required(item.value, ann_s, default_req)
                        fields[fname] = {"required": required, "type": ann_s}
                models[node.name] = fields
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not item.name.startswith("_") or item.name == "__init__":
                        functions[f"{node.name}.{item.name}"] = _extract_py_func_contract(item, drop_self=True)

    _extract_cli_flags_from_scope(tree.body, cli_flags, subcommands)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _extract_cli_flags_from_scope(node.body, cli_flags, subcommands)

    return {"functions": functions, "models": models, "classes": classes, "cli_flags": cli_flags, "subcommands": subcommands}


def _diff_func_sigs(
    rel_path: str, sym: str, b_fn: Dict[str, Any], h_fn: Dict[str, Any], changes: List[Dict[str, Any]]
) -> None:
    if b_fn["async"] != h_fn["async"]:
        changes.append({
            "classification": "BREAKING",
            "kind": "async_kind_changed",
            "file": rel_path,
            "symbol": sym,
            "detail": f"Callable '{sym}' changed between sync and async.",
        })
    if b_fn["has_vararg"] and not h_fn["has_vararg"]:
        changes.append({
            "classification": "BREAKING",
            "kind": "varargs_removed",
            "file": rel_path,
            "symbol": sym,
            "detail": f"Callable '{sym}' removed *args variadic positional support.",
        })
    if b_fn["has_kwarg"] and not h_fn["has_kwarg"]:
        changes.append({
            "classification": "BREAKING",
            "kind": "kwargs_removed",
            "file": rel_path,
            "symbol": sym,
            "detail": f"Callable '{sym}' removed **kwargs variadic keyword support.",
        })

    b_pos = b_fn["pos_params"]
    h_pos = h_fn["pos_params"]
    h_names = [n for n, _r, _k in h_pos]
    b_map = {n: (req, kind) for n, req, kind in b_pos}
    h_map = {n: (req, kind) for n, req, kind in h_pos}

    for idx, (b_name, b_req, b_kind) in enumerate(b_pos):
        if b_name not in h_map:
            if b_name in h_fn["kw_params"]:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "param_moved_to_kwonly",
                    "file": rel_path,
                    "symbol": sym,
                    "detail": f"Positional parameter '{b_name}' moved to keyword-only in '{sym}'.",
                })
                if not b_req and h_fn["kw_params"][b_name]:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "param_default_removed",
                        "file": rel_path,
                        "symbol": sym,
                        "detail": f"Parameter '{b_name}' in '{sym}' lost its default value (optional -> required).",
                    })
            elif not h_fn["has_vararg"] and not h_fn["has_kwarg"]:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "param_removed",
                    "file": rel_path,
                    "symbol": sym,
                    "detail": f"Removed parameter '{b_name}' from '{sym}'.",
                })
        else:
            _h_req, h_kind = h_map[b_name]
            if b_kind == "pos_or_kw" and h_kind == "posonly" and not h_fn["has_kwarg"]:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "param_became_posonly",
                    "file": rel_path,
                    "symbol": sym,
                    "detail": f"Parameter '{b_name}' in '{sym}' became positional-only ('/'), breaking keyword callers.",
                })
            if idx < len(h_names) and h_names[idx] != b_name:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "param_reordered",
                    "file": rel_path,
                    "symbol": sym,
                    "detail": f"Positional parameter order changed at '{b_name}' in '{sym}'.",
                })

    for h_name, h_req, _h_kind in h_pos:
        if h_name not in b_map and h_name not in b_fn["kw_params"]:
            changes.append({
                "classification": "BREAKING" if h_req else "ADDITIVE",
                "kind": "required_param_added" if h_req else "optional_param_added",
                "file": rel_path,
                "symbol": sym,
                "detail": f"Added {'required' if h_req else 'optional'} parameter '{h_name}' to '{sym}'.",
            })
        elif h_name in b_map and (not b_map[h_name][0]) and h_req:
            changes.append({
                "classification": "BREAKING",
                "kind": "param_default_removed",
                "file": rel_path,
                "symbol": sym,
                "detail": f"Parameter '{h_name}' in '{sym}' lost its default value (optional -> required).",
            })
        elif h_name not in b_map and h_name in b_fn["kw_params"]:
            if _h_kind == "posonly" and not h_fn["has_kwarg"]:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "param_became_posonly",
                    "file": rel_path,
                    "symbol": sym,
                    "detail": f"Keyword-only parameter '{h_name}' in '{sym}' became positional-only ('/').",
                })
            if (not b_fn["kw_params"][h_name]) and h_req:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "param_default_removed",
                    "file": rel_path,
                    "symbol": sym,
                    "detail": f"Parameter '{h_name}' in '{sym}' lost its default value (optional -> required).",
                })

    for kw_name in sorted(set(b_fn["kw_params"].keys()) | set(h_fn["kw_params"].keys())):
        if kw_name in b_fn["kw_params"] and kw_name not in h_fn["kw_params"] and kw_name not in h_map:
            if not h_fn["has_kwarg"]:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "kwonly_param_removed",
                    "file": rel_path,
                    "symbol": sym,
                    "detail": f"Removed keyword-only parameter '{kw_name}' from '{sym}'.",
                })
        elif kw_name not in b_fn["kw_params"] and kw_name in h_fn["kw_params"] and kw_name not in b_map:
            req = h_fn["kw_params"][kw_name]
            changes.append({
                "classification": "BREAKING" if req else "ADDITIVE",
                "kind": "required_kwonly_param_added" if req else "optional_kwonly_param_added",
                "file": rel_path,
                "symbol": sym,
                "detail": f"Added {'required' if req else 'optional'} keyword-only parameter '{kw_name}' to '{sym}'.",
            })
        elif kw_name in b_fn["kw_params"] and kw_name in h_fn["kw_params"]:
            if not b_fn["kw_params"][kw_name] and h_fn["kw_params"][kw_name]:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "kwonly_param_became_required",
                    "file": rel_path,
                    "symbol": sym,
                    "detail": f"Keyword-only parameter '{kw_name}' in '{sym}' became required.",
                })


def _diff_python(
    rel_path: str,
    base_text: Optional[str],
    head_text: Optional[str],
    changes: List[Dict[str, Any]],
    parse_errors: List[Dict[str, str]],
) -> None:
    b_c = _extract_python_contracts(rel_path, base_text, parse_errors)
    h_c = _extract_python_contracts(rel_path, head_text, parse_errors)
    if b_c is None or h_c is None:
        changes.append({
            "classification": "BREAKING",
            "kind": "python_contract_parse_error",
            "file": rel_path,
            "symbol": rel_path,
            "detail": "Python AST failed to parse under current interpreter; refusing to certify contract non-breaking.",
        })
        return

    b_fns, h_fns = b_c["functions"], h_c["functions"]
    for fn_name in sorted(set(b_fns.keys()) | set(h_fns.keys())):
        if fn_name in b_fns and fn_name not in h_fns:
            changes.append({
                "classification": "BREAKING",
                "kind": "symbol_removed",
                "file": rel_path,
                "symbol": fn_name,
                "detail": f"Removed public callable '{fn_name}'.",
            })
        elif fn_name not in b_fns and fn_name in h_fns:
            changes.append({
                "classification": "ADDITIVE",
                "kind": "symbol_added",
                "file": rel_path,
                "symbol": fn_name,
                "detail": f"Added public callable '{fn_name}'.",
            })
        else:
            _diff_func_sigs(rel_path, fn_name, b_fns[fn_name], h_fns[fn_name], changes)

    b_classes, h_classes = b_c["classes"], h_c["classes"]
    b_models, h_models = b_c["models"], h_c["models"]
    for c_name in sorted(b_classes | h_classes):
        if c_name in b_models or c_name in h_models:
            continue
        if c_name in b_classes and c_name not in h_classes:
            changes.append({
                "classification": "BREAKING",
                "kind": "class_removed",
                "file": rel_path,
                "symbol": c_name,
                "detail": f"Removed public class '{c_name}'.",
            })
        elif c_name not in b_classes and c_name in h_classes:
            changes.append({
                "classification": "ADDITIVE",
                "kind": "class_added",
                "file": rel_path,
                "symbol": c_name,
                "detail": f"Added public class '{c_name}'.",
            })
    for m_name in sorted(set(b_models.keys()) | set(h_models.keys())):
        if m_name in b_models and m_name not in h_models:
            changes.append({
                "classification": "BREAKING",
                "kind": "model_removed",
                "file": rel_path,
                "symbol": m_name,
                "detail": f"Removed public schema/dataclass '{m_name}'.",
            })
            continue
        if m_name not in b_models and m_name in h_models:
            changes.append({
                "classification": "ADDITIVE",
                "kind": "model_added",
                "file": rel_path,
                "symbol": m_name,
                "detail": f"Added public schema/dataclass '{m_name}'.",
            })
            continue
        bf, hf = b_models[m_name], h_models[m_name]
        for fname in sorted(set(bf.keys()) | set(hf.keys())):
            fsym = f"{m_name}.{fname}"
            if fname in bf and fname not in hf:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "field_removed",
                    "file": rel_path,
                    "symbol": fsym,
                    "detail": f"Removed field '{fsym}'.",
                })
            elif fname not in bf and fname in hf:
                req = hf[fname]["required"]
                changes.append({
                    "classification": "BREAKING" if req else "ADDITIVE",
                    "kind": "required_field_added" if req else "optional_field_added",
                    "file": rel_path,
                    "symbol": fsym,
                    "detail": f"Added {'required' if req else 'optional'} field '{fsym}'.",
                })
            else:
                if not bf[fname]["required"] and hf[fname]["required"]:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "field_became_required",
                        "file": rel_path,
                        "symbol": fsym,
                        "detail": f"Field '{fsym}' changed from defaulted/optional to required.",
                    })
                if bf[fname]["type"] and hf[fname]["type"] and bf[fname]["type"] != hf[fname]["type"]:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "field_type_changed",
                        "file": rel_path,
                        "symbol": fsym,
                        "detail": f"Field '{fsym}' annotation changed from {bf[fname]['type']!r} to {hf[fname]['type']!r}.",
                    })

    b_flags, h_flags = b_c["cli_flags"], h_c["cli_flags"]
    b_subcmds = b_c.get("subcommands", set())
    is_brand_new_file = base_text is None
    for fl in sorted(set(b_flags.keys()) | set(h_flags.keys())):
        if fl in b_flags and fl not in h_flags:
            changes.append({
                "classification": "BREAKING",
                "kind": "cli_flag_removed",
                "file": rel_path,
                "symbol": fl,
                "detail": f"Removed CLI flag '{fl}'.",
            })
        elif fl not in b_flags and fl in h_flags:
            subcmd = h_flags[fl].get("subcommand")
            is_new_subcmd = bool(subcmd and subcmd not in b_subcmds)
            req = bool(h_flags[fl]["required"]) and not is_brand_new_file and not is_new_subcmd
            changes.append({
                "classification": "BREAKING" if req else "ADDITIVE",
                "kind": "cli_flag_required_added" if req else "cli_flag_added",
                "file": rel_path,
                "symbol": fl,
                "detail": f"Added {'required' if h_flags[fl]['required'] else 'optional'} CLI flag '{fl}'.",
            })
        else:
            if not b_flags[fl]["required"] and h_flags[fl]["required"]:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "cli_flag_became_required",
                    "file": rel_path,
                    "symbol": fl,
                    "detail": f"CLI flag '{fl}' changed to required=True.",
                })
            bc, hc = b_flags[fl]["choices"], h_flags[fl]["choices"]
            if bc is not None and hc is not None:
                dropped = [c for c in bc if c not in hc]
                if dropped:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "cli_flag_choices_narrowed",
                        "file": rel_path,
                        "symbol": fl,
                        "detail": f"CLI flag '{fl}' dropped choices: {dropped!r}.",
                    })


def _strip_ts_comments(src: str) -> str:
    """Strip `//...` and `/*...*/` comments outside `'...'`, `\"...\"`, `` `...` ``, and `/regex/` literals."""
    out: List[str] = []
    n = len(src)
    i = 0
    in_quote: Optional[str] = None
    prev_sig = ";"
    while i < n:
        ch = src[i]
        if in_quote is not None:
            if in_quote in ("'", '"', "/") and ch == "\n":
                # Single/double quotes and regex literals cannot span unescaped newlines
                in_quote = None
                out.append(ch)
                i += 1
                continue
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
                prev_sig = ch
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                if src[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            out.append(" ")
            continue
        if ch == "/" and prev_sig in ("=", "(", "[", ",", ":", "!", "&", "|", "?", ";", "{", "}"):
            in_quote = "/"
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        if not ch.isspace():
            prev_sig = ch
        i += 1
    return "".join(out)


def _extract_balanced_span(src: str, start_pos: int, open_ch: str, close_ch: str) -> Optional[Tuple[str, int]]:
    """Given `src[start_pos] == open_ch`, return `(inner_text, close_idx)` handling nested delimiters, quotes & `=>`."""
    n = len(src)
    if start_pos >= n or src[start_pos] != open_ch:
        return None
    depth = 1
    i = start_pos + 1
    in_quote: Optional[str] = None
    while i < n:
        ch = src[i]
        if in_quote is not None:
            if in_quote in ("'", '"') and ch == "\n":
                in_quote = None
            elif ch == "\\" and i + 1 < n:
                i += 2
                continue
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            if ch == ">" and i > 0 and src[i - 1] == "=":
                i += 1
                continue
            depth -= 1
            if depth == 0:
                return src[start_pos + 1 : i], i
        i += 1
    return None


def _split_top_level_delims(raw: str, seps: Set[str]) -> List[str]:
    parts: List[str] = []
    cur: List[str] = []
    depth = 0
    in_quote: Optional[str] = None
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_quote is not None:
            cur.append(ch)
            if in_quote in ("'", '"') and ch == "\n":
                in_quote = None
            elif ch == "\\" and i + 1 < n:
                cur.append(raw[i + 1])
                i += 2
                continue
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            cur.append(ch)
        elif ch in ("<", "(", "[", "{"):
            depth += 1
            cur.append(ch)
        elif ch in (">", ")", "]", "}"):
            # Ignore `=>` arrow token so `cb: (x: T) => void` does not decrement depth!
            if ch == ">" and i > 0 and raw[i - 1] == "=":
                cur.append(ch)
            else:
                depth = max(0, depth - 1)
                cur.append(ch)
        elif depth == 0 and ch in seps:
            item = "".join(cur).strip()
            if item:
                parts.append(item)
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_top_level_param_default(param_decl: str) -> Tuple[str, bool]:
    """Return `(decl_before_default, has_top_level_default)` ignoring `=` inside `<...>`/`(...)` or `=>`."""
    depth = 0
    in_quote: Optional[str] = None
    n = len(param_decl)
    i = 0
    while i < n:
        ch = param_decl[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
        elif ch in ("<", "(", "[", "{"):
            depth += 1
        elif ch in (">", ")", "]", "}"):
            if ch == ">" and i > 0 and param_decl[i - 1] == "=":
                pass
            else:
                depth = max(0, depth - 1)
        elif ch == "=" and depth == 0:
            nxt = param_decl[i + 1] if i + 1 < n else ""
            prv = param_decl[i - 1] if i > 0 else ""
            if nxt not in (">", "=") and prv not in ("!", "<", ">", "="):
                return param_decl[:i].strip(), True
        i += 1
    return param_decl.strip(), False


def _find_ts_interface_body_brace(src: str, pos: int) -> int:
    """Scan past optional `extends ...` clauses (ignoring `{...}` nested inside `<...>`/`(...)`/`[...]`) to the body `{`."""
    n = len(src)
    hdr_depth = 0
    in_quote: Optional[str] = None
    i = pos
    while i < n:
        ch = src[i]
        if in_quote is not None:
            if in_quote in ("'", '"') and ch == "\n":
                in_quote = None
            elif ch == "\\" and i + 1 < n:
                i += 2
                continue
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
        elif ch in ("<", "(", "["):
            hdr_depth += 1
        elif ch in (">", ")", "]"):
            if ch == ">" and i > 0 and src[i - 1] == "=":
                pass
            else:
                hdr_depth = max(0, hdr_depth - 1)
        elif ch == "{":
            if hdr_depth == 0:
                return i
            nested = _extract_balanced_span(src, i, "{", "}")
            if nested is None:
                return -1
            i = nested[1] + 1
            continue
        elif ch == ";" and hdr_depth == 0:
            return -1
        i += 1
    return -1


def _parse_ts_object_fields(body: str) -> Dict[str, Dict[str, Any]]:
    fields: Dict[str, Dict[str, Any]] = {}
    for stmt in _split_top_level_delims(body, {";", ",", "\n"}):
        fm = TS_FIELD_RE.match(stmt)
        if fm:
            fname, opt_q, ftype = fm.groups()
            fields[fname] = {"required": opt_q != "?", "type": re.sub(r"\s+", " ", ftype.strip())}
    return fields


def _skip_ts_generics(src: str, pos: int) -> int:
    n = len(src)
    while pos < n and src[pos].isspace():
        pos += 1
    if pos < n and src[pos] == "<":
        span = _extract_balanced_span(src, pos, "<", ">")
        if span is not None:
            return span[1] + 1
    return pos


def _extract_ts_contracts(source: Optional[str]) -> Dict[str, Any]:
    if source is None:
        return {"types": {}, "functions": {}}
    cleaned = _strip_ts_comments(source)
    types: Dict[str, Dict[str, Dict[str, Any]]] = {}

    for m_if in TS_EXPORT_IFACE_HEAD_RE.finditer(cleaned):
        tname = m_if.group(1)
        pos = _skip_ts_generics(cleaned, m_if.end())
        brace_pos = _find_ts_interface_body_brace(cleaned, pos)
        if brace_pos != -1:
            span = _extract_balanced_span(cleaned, brace_pos, "{", "}")
            if span is not None:
                types[tname] = _parse_ts_object_fields(span[0])

    for m_ty in TS_EXPORT_TYPE_HEAD_RE.finditer(cleaned):
        tname = m_ty.group(1)
        pos = _skip_ts_generics(cleaned, m_ty.end())
        while pos < len(cleaned) and cleaned[pos].isspace():
            pos += 1
        if pos >= len(cleaned) or cleaned[pos] != "=":
            continue
        cur = pos + 1
        while cur < len(cleaned) and cleaned[cur].isspace():
            cur += 1
        if cur < len(cleaned) and cleaned[cur] == "{":
            span = _extract_balanced_span(cleaned, cur, "{", "}")
            if span is not None:
                types[tname] = _parse_ts_object_fields(span[0])

    functions: Dict[str, List[Tuple[str, bool]]] = {}
    for m_fn in TS_EXPORT_FUNC_HEAD_RE.finditer(cleaned):
        fn_name = m_fn.group(2)
        pos = _skip_ts_generics(cleaned, m_fn.end())
        while pos < len(cleaned) and cleaned[pos].isspace():
            pos += 1
        if pos >= len(cleaned) or cleaned[pos] != "(":
            continue
        span = _extract_balanced_span(cleaned, pos, "(", ")")
        if span is None:
            continue
        norm_params = re.sub(r"\s+", " ", span[0])
        params: List[Tuple[str, bool]] = []
        for p in _split_top_level_delims(norm_params, {","}):
            if p.startswith("..."):
                continue
            before_def, has_default = _split_top_level_param_default(p)
            lhs = before_def.split(":", 1)[0].strip()
            is_opt = lhs.endswith("?") or has_default
            pname = lhs.rstrip("?").strip()
            if pname:
                params.append((pname, not is_opt))
        functions[fn_name] = params
    return {"types": types, "functions": functions}


def _diff_typescript(rel_path: str, base_text: Optional[str], head_text: Optional[str], changes: List[Dict[str, Any]]) -> None:
    b_c = _extract_ts_contracts(base_text)
    h_c = _extract_ts_contracts(head_text)
    bt, ht = b_c["types"], h_c["types"]
    for tname in sorted(set(bt.keys()) | set(ht.keys())):
        if tname in bt and tname not in ht:
            changes.append({
                "classification": "BREAKING",
                "kind": "ts_type_removed",
                "file": rel_path,
                "symbol": tname,
                "detail": f"Removed exported TypeScript type/interface '{tname}'.",
            })
            continue
        if tname not in bt and tname in ht:
            changes.append({
                "classification": "ADDITIVE",
                "kind": "ts_type_added",
                "file": rel_path,
                "symbol": tname,
                "detail": f"Added exported TypeScript type/interface '{tname}'.",
            })
            continue
        bf, hf = bt[tname], ht[tname]
        for fname in sorted(set(bf.keys()) | set(hf.keys())):
            fsym = f"{tname}.{fname}"
            if fname in bf and fname not in hf:
                changes.append({
                    "classification": "BREAKING",
                    "kind": "ts_field_removed",
                    "file": rel_path,
                    "symbol": fsym,
                    "detail": f"Removed field '{fsym}'.",
                })
            elif fname not in bf and fname in hf:
                req = hf[fname]["required"]
                changes.append({
                    "classification": "BREAKING" if req else "ADDITIVE",
                    "kind": "ts_required_field_added" if req else "ts_optional_field_added",
                    "file": rel_path,
                    "symbol": fsym,
                    "detail": f"Added {'required' if req else 'optional'} field '{fsym}'.",
                })
            else:
                if not bf[fname]["required"] and hf[fname]["required"]:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "ts_field_became_required",
                        "file": rel_path,
                        "symbol": fsym,
                        "detail": f"Field '{fsym}' changed from optional ('?') to required.",
                    })
                if bf[fname]["type"] != hf[fname]["type"]:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "ts_field_type_changed",
                        "file": rel_path,
                        "symbol": fsym,
                        "detail": f"Field '{fsym}' type changed from {bf[fname]['type']!r} to {hf[fname]['type']!r}.",
                    })

    bfn, hfn = b_c["functions"], h_c["functions"]
    for fn_name in sorted(set(bfn.keys()) | set(hfn.keys())):
        if fn_name in bfn and fn_name not in hfn:
            changes.append({
                "classification": "BREAKING",
                "kind": "ts_function_removed",
                "file": rel_path,
                "symbol": fn_name,
                "detail": f"Removed exported TypeScript function '{fn_name}'.",
            })
        elif fn_name not in bfn and fn_name in hfn:
            changes.append({
                "classification": "ADDITIVE",
                "kind": "ts_function_added",
                "file": rel_path,
                "symbol": fn_name,
                "detail": f"Added exported TypeScript function '{fn_name}'.",
            })
        else:
            b_list = bfn[fn_name]
            h_list = hfn[fn_name]
            bp = dict(b_list)
            hp = dict(h_list)
            h_names = [n for n, _ in h_list]
            for idx, (pn, _breq) in enumerate(b_list):
                if pn not in hp:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "ts_param_removed",
                        "file": rel_path,
                        "symbol": fn_name,
                        "detail": f"Removed parameter '{pn}' from '{fn_name}'.",
                    })
                elif idx < len(h_names) and h_names[idx] != pn:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "ts_param_reordered",
                        "file": rel_path,
                        "symbol": fn_name,
                        "detail": f"Parameter order changed at '{pn}' in '{fn_name}'.",
                    })
            for pn, preq in h_list:
                if pn not in bp:
                    changes.append({
                        "classification": "BREAKING" if preq else "ADDITIVE",
                        "kind": "ts_required_param_added" if preq else "ts_optional_param_added",
                        "file": rel_path,
                        "symbol": fn_name,
                        "detail": f"Added {'required' if preq else 'optional'} parameter '{pn}' to '{fn_name}'.",
                    })
                elif (not bp[pn]) and preq:
                    changes.append({
                        "classification": "BREAKING",
                        "kind": "ts_param_became_required",
                        "file": rel_path,
                        "symbol": fn_name,
                        "detail": f"Parameter '{pn}' in '{fn_name}' changed from optional to required.",
                    })


def analyze_contract_diff(
    repo: pathlib.Path,
    base_ref: str,
    head_ref: str = "HEAD",
    paths: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    b_clean = _validate_git_ref(base_ref, "--base")
    h_clean = _validate_git_ref(head_ref, "--head")
    rel_paths = _validate_rel_paths(paths or [])

    rb = _run_git(repo, ["rev-parse", "--verify", "-q", f"{b_clean}^{{commit}}"])
    if rb.returncode != 0:
        raise ValueError(f"cannot resolve --base commit {b_clean!r}")
    base_sha = rb.stdout.strip()
    rh = _run_git(repo, ["rev-parse", "--verify", "-q", f"{h_clean}^{{commit}}"])
    if rh.returncode != 0:
        raise ValueError(f"cannot resolve --head commit {h_clean!r}")
    head_sha = rh.stdout.strip()

    ns_args = ["diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-status", "-z", base_sha, head_sha, "--"]
    if rel_paths:
        ns_args.extend(rel_paths)
    ns_proc = _run_git(repo, ns_args, binary=True)
    if ns_proc.returncode != 0:
        raise ValueError(f"git diff failed: {ns_proc.stderr.decode('utf-8', 'replace').strip()}")

    toks = ns_proc.stdout.split(b"\x00")
    changed_paths: List[str] = []
    seen_p: Set[str] = set()
    idx = 0
    while idx + 1 < len(toks):
        st_tok = toks[idx].decode("utf-8", "replace")
        p_tok = toks[idx + 1].decode("utf-8", "replace")
        idx += 2
        if st_tok and p_tok and p_tok not in seen_p:
            seen_p.add(p_tok)
            changed_paths.append(p_tok)

    changes: List[Dict[str, Any]] = []
    parse_errors: List[Dict[str, str]] = []
    inspected_files: List[str] = []

    for rel in sorted(changed_paths):
        b_blob = _read_git_blob(repo, base_sha, rel)
        h_blob = _read_git_blob(repo, head_sha, rel)
        if _is_openapi_file(rel, h_blob if h_blob is not None else b_blob):
            inspected_files.append(rel)
            _diff_openapi(rel, b_blob, h_blob, changes, parse_errors)
        elif rel.endswith(".py") and not PY_TEST_PATH_RE.search(rel):
            inspected_files.append(rel)
            _diff_python(rel, b_blob, h_blob, changes, parse_errors)
        elif rel.endswith((".ts", ".tsx", ".d.ts")) and not TS_TEST_PATH_RE.search(rel):
            inspected_files.append(rel)
            _diff_typescript(rel, b_blob, h_blob, changes)

    changes.sort(key=lambda c: (0 if c["classification"] == "BREAKING" else 1, c["file"], c["symbol"], c["kind"]))
    breaking = [c for c in changes if c["classification"] == "BREAKING"]
    additive = [c for c in changes if c["classification"] == "ADDITIVE"]

    return {
        "base_sha": base_sha,
        "head_sha": head_sha,
        "inspected_files": inspected_files,
        "breaking_count": len(breaking),
        "additive_count": len(additive),
        "changes": changes,
        "parse_errors": parse_errors,
    }


def _run_selfcheck() -> int:
    tmp = tempfile.mkdtemp(prefix="sm-contract-diff-")
    try:
        repo = pathlib.Path(tmp) / "repo"
        repo.mkdir(mode=0o700)
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, env=_clean_git_env())

        (repo / "openapi.json").write_text(
            json.dumps({
                "openapi": "3.0.0",
                "paths": {
                    "/v1/items": {
                        "get": {
                            "parameters": [{"name": "limit", "in": "query", "required": False}],
                            "responses": {
                                "200": {
                                    "content": {
                                        "application/json": {
                                            "schema": {"type": "object", "required": ["id", "name"], "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}
                                        }
                                    }
                                }
                            },
                        },
                        "delete": {"responses": {"200": {}}},
                    }
                },
            }),
            encoding="utf-8",
        )
        (repo / "service.py").write_text(
            "import argparse\n"
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class OrderSpec:\n"
            "    order_id: str\n"
            "    note: str = ''\n"
            "def submit_order(order_id: str, dry_run: bool = False) -> bool:\n"
            "    return True\n"
            "def build_cli():\n"
            "    p = argparse.ArgumentParser()\n"
            "    p.add_argument('--format', choices=['json', 'text'])\n"
            "    p.add_argument('--legacy')\n"
            "    return p\n",
            encoding="utf-8",
        )
        (repo / "sdk.ts").write_text(
            "export interface UserDTO {\n  id: string;\n  nickname?: string;\n}\n"
            "export interface ChildConfig extends Omit<{ id: string }, 'id'> {\n  apiKey?: string;\n}\n"
            "export function fetchUser<T, R = (item: T) => string>(\n"
            "  id: string,\n"
            "  opts: Box<(x: string) => void, K = string>,\n"
            "): Promise<UserDTO> { return null as any; }\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v1"], check=True, env=_clean_git_env())

        # Purely additive commit -> breaking_count == 0, additive_count > 0
        (repo / "service.py").write_text(
            "import argparse\n"
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class OrderSpec:\n"
            "    order_id: str\n"
            "    note: str = ''\n"
            "    tag: str = 'std'\n"
            "def submit_order(order_id: str, dry_run: bool = False, timeout: int = 30) -> bool:\n"
            "    return True\n"
            "def build_cli():\n"
            "    p = argparse.ArgumentParser()\n"
            "    p.add_argument('--format', choices=['json', 'text'])\n"
            "    p.add_argument('--legacy')\n"
            "    p.add_argument('--verbose', action='store_true')\n"
            "    return p\n"
            "if __name__ == '__main__':\n"
            "    mp = argparse.ArgumentParser()\n"
            "    sub = mp.add_subparsers(dest='cmd')\n"
            "    rel = sub.add_parser('release')\n"
            "    rel.add_argument('--token', required=False)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "v1.1-additive"], check=True, env=_clean_git_env())
        r_add = analyze_contract_diff(repo, "HEAD~1", "HEAD")
        assert r_add["breaking_count"] == 0, f"expected 0 breaking changes, got: {r_add}"
        assert r_add["additive_count"] == 4, f"expected 4 additive changes, got: {r_add}"

        # Breaking commit across OpenAPI + Python + TypeScript
        (repo / "openapi.json").write_text(
            json.dumps({
                "openapi": "3.0.0",
                "paths": {
                    "/v1/items": {
                        "get": {
                            "parameters": [{"name": "limit", "in": "query", "required": True}],
                            "responses": {
                                "200": {
                                    "content": {
                                        "application/json": {
                                            "schema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}
                                        }
                                    }
                                }
                            },
                        }
                    }
                },
            }),
            encoding="utf-8",
        )
        (repo / "service.py").write_text(
            "import argparse\n"
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class OrderSpec:\n"
            "    order_id: str\n"
            "    tenant_id: str\n"
            "def submit_order(order_id: str, tenant_id: str) -> bool:\n"
            "    return True\n"
            "def build_cli():\n"
            "    p = argparse.ArgumentParser()\n"
            "    p.add_argument('--format', choices=['json'])\n"
            "    return p\n"
            "if __name__ == '__main__':\n"
            "    mp = argparse.ArgumentParser()\n"
            "    sub = mp.add_subparsers(dest='cmd')\n"
            "    rel = sub.add_parser('release')\n"
            "    rel.add_argument('--token', required=True)\n",
            encoding="utf-8",
        )
        (repo / "sdk.ts").write_text(
            "export interface UserDTO {\n  id: string;\n  nickname: string;\n}\n"
            "export interface ChildConfig extends Omit<{ id: string }, 'id'> {\n  apiKey: string;\n}\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "v2-breaking"], check=True, env=_clean_git_env())
        r_brk = analyze_contract_diff(repo, "HEAD~1", "HEAD")
        kinds = {c["kind"] for c in r_brk["changes"] if c["classification"] == "BREAKING"}
        symbols = {c["symbol"] for c in r_brk["changes"] if c["classification"] == "BREAKING"}
        for expected_kind in (
            "method_removed",
            "request_param_became_required",
            "response_property_removed",
            "required_field_added",
            "required_param_added",
            "cli_flag_removed",
            "cli_flag_became_required",
            "cli_flag_choices_narrowed",
            "ts_field_became_required",
            "ts_function_removed",
        ):
            assert expected_kind in kinds, f"missing breaking kind {expected_kind!r} in {kinds}"
        assert "release --token" in symbols, f"expected subcommand-scoped 'release --token' in {symbols}"
        assert "ChildConfig.apiKey" in symbols, f"expected ChildConfig.apiKey (past Omit<...>) in {symbols}"
        assert "fetchUser" in symbols, f"expected generic arrow-default fetchUser in {symbols}"
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)

    print("OK (contract-diff selfcheck)")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv in (["--selfcheck"], ["selfcheck"]):
        return _run_selfcheck()

    parser = argparse.ArgumentParser(
        description="Structural breaking vs additive contract diff across OpenAPI, Python, and TypeScript."
    )
    parser.add_argument("--repo", default=".", help="Target git repository root (default: .)")
    parser.add_argument("--base", dest="base_ref", required=True, help="Base git commit-ish")
    parser.add_argument("--head", dest="head_ref", default="HEAD", help="Head git commit-ish (default: HEAD)")
    parser.add_argument("--paths", nargs="*", default=[], help="Optional repo-relative paths to restrict analysis")
    parser.add_argument("--json", action="store_true", help="Emit JSON contract diff report")
    parser.add_argument("--fail-on-breaking", action="store_true", help="Exit 1 when any BREAKING contract change is found")
    parser.add_argument("--selfcheck", action="store_true", help="Run built-in hermetic selfcheck")
    args = parser.parse_args(raw_argv)

    if args.selfcheck:
        return _run_selfcheck()

    try:
        repo = _validate_repo_root(args.repo)
        report = analyze_contract_diff(repo, args.base_ref, args.head_ref, args.paths)
    except ValueError as exc:
        print(f"contract-diff: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"contract-diff ({report['base_sha'][:7]}..{report['head_sha'][:7]}): "
            f"{report['breaking_count']} BREAKING, {report['additive_count']} ADDITIVE"
        )
        for ch in report["changes"]:
            print(f"  [{ch['classification']}] {ch['file']} :: {ch['symbol']} ({ch['kind']}) -- {ch['detail']}")

    if args.fail_on_breaking and report["breaking_count"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
