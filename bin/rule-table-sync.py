#!/usr/bin/env python3
"""rule-table-sync.py -- zero-dependency stdlib verifier & sealer for rule-table@1 specs.

  rule-table-sync.py check  [--repo DIR] [--dir REL_DIR] [--table FILE]... [--json]
  rule-table-sync.py seal   [--repo DIR] <FILE> [<FILE> ...]
  rule-table-sync.py impact [--repo DIR] [--dir REL_DIR] [--base REF | --staged | --worktree]
                            [--allow-declarations] [--declarations-file FILE] [--warn-only] [--json]
  rule-table-sync.py --selfcheck | selfcheck

Deterministic SHA-256 sealing (rows_sha256), negative-control pinning, source_is_code_only grounding,
and strict xfail / known_violation verification with zero eval/exec and O_NOFOLLOW confinement.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import math
import os
import pathlib
import posixpath
import re
import stat
import subprocess
import tempfile
from typing import Dict, List, Optional, Set, Tuple

SCHEMA_ID = "rule-table@1"
COMPONENT_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
ROW_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
IMPACT_DECL_RE = re.compile(
    r"^(?:Rule-Table-Impact|Model-Impact):\s*none\s*\(\s*([a-z0-9][a-z0-9_-]{0,63})\s*\)\s*:\s*(\S.*)$",
    re.M,
)

MAX_FILE_BYTES = 1024 * 1024
MAX_ROWS = 5000
MAX_TABLES = 200
MAX_JSON_DEPTH = 12

_SCRUB_GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_CONFIG_PARAMETERS",
)


def _strict_json_loads(text: str):
    def _bad_const(val: str):
        raise ValueError(f"non-standard JSON constant {val!r}")
    return json.loads(text, parse_constant=_bad_const)


def _walk_onerror(err: OSError) -> None:
    raise ValueError(f"untraversable directory during rule-table walk: {err}") from err


def _validate_repo_root(raw_repo: str) -> str:
    abs_r = os.path.abspath(raw_repo)
    if not _check_no_symlink_ancestors(abs_r):
        raise ValueError(f"symlinked --repo path refused: {raw_repo}")
    if not os.path.lexists(abs_r):
        raise ValueError(f"repository directory not found: {raw_repo}")
    lst = os.lstat(abs_r)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
        raise ValueError(f"--repo is not a regular non-symlink directory: {raw_repo}")
    return os.path.realpath(abs_r)


def _validate_team_mode() -> None:
    v = os.environ.get("SM_TEAM_MODE")
    if v not in (None, "", "0", "1"):
        raise ValueError(f"invalid SM_TEAM_MODE={v!r}: expected unset, 0, or 1")


def _has_location(text: str) -> bool:
    if "[NOLOC]" in text:
        return True
    for m in re.finditer(r"[^\s:]+:\d+(?:,\d+)*", text):
        cand = m.group(0)
        if cand.startswith("//") or not any(c.isalpha() for c in cand):
            continue
        return True
    return False


def _check_no_symlink_ancestors(path_str: str) -> bool:
    abs_p = os.path.abspath(path_str)
    parts = [seg for seg in abs_p.split(os.sep) if seg]
    cur = os.sep
    for seg in parts:
        cur = os.path.join(cur, seg)
        try:
            st = os.lstat(cur)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            if cur in ("/var", "/tmp", "/etc"):
                try:
                    if os.readlink(cur) == f"private{cur}":
                        cur = os.path.realpath(cur)
                        continue
                except OSError:
                    pass
            return False
    return True


def _validate_rel_repo_path(raw: str, label: str = "path") -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be a string")
    s = raw.strip()
    if s.startswith("./"):
        s = s[2:]
    if not s or s.startswith("/") or s.startswith("-") or "\\" in s or "\x00" in s:
        raise ValueError(f"invalid or unsafe {label}: {raw!r}")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        raise ValueError(f"control character in {label}: {raw!r}")
    segs = s.split("/")
    if any(seg in ("", ".", "..", ".git") for seg in segs):
        raise ValueError(f"disallowed segment in {label}: {raw!r}")
    norm = posixpath.normpath(s)
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/"):
        raise ValueError(f"non-canonical {label}: {raw!r}")
    return norm


def _resolve_confined(repo_real: str, rel_path: str, label: str = "path") -> str:
    norm = _validate_rel_repo_path(rel_path, label=label)
    cand = os.path.join(repo_real, *norm.split("/"))
    if not _check_no_symlink_ancestors(cand):
        raise ValueError(f"symlinked path or ancestor refused for {label}: {rel_path!r}")
    cand_abs = os.path.abspath(cand)
    if os.path.commonpath([repo_real, cand_abs]) != repo_real or cand_abs == repo_real:
        raise ValueError(f"{label} escapes repository root: {rel_path!r}")
    return cand_abs


def _read_confined_regular_text(full_path: str, max_bytes: int = MAX_FILE_BYTES) -> str:
    if not _check_no_symlink_ancestors(full_path):
        raise ValueError(f"symlinked path refused: {full_path}")
    try:
        lst = os.lstat(full_path)
    except FileNotFoundError as exc:
        raise ValueError(f"file not found: {full_path}") from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise ValueError(f"not a regular non-symlink file: {full_path}")
    fd = os.open(full_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            raise ValueError(f"file changed or non-regular during open: {full_path}")
        chunks: List[bytes] = []
        tot = 0
        while tot <= max_bytes:
            buf = os.read(fd, min(65536, max_bytes + 1 - tot))
            if not buf:
                break
            chunks.append(buf)
            tot += len(buf)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise ValueError(f"file exceeds {max_bytes}-byte cap: {full_path}")
    if b"\x00" in raw:
        raise ValueError(f"binary NUL byte in text file: {full_path}")
    return raw.decode("utf-8").replace("\r\n", "\n")


def _check_json_depth_and_scalars(obj: object, depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise ValueError(f"JSON nesting exceeds max depth {MAX_JSON_DEPTH}")
    if obj is None or isinstance(obj, (bool, str, int)):
        return
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError("non-finite float in JSON")
        return
    if isinstance(obj, list):
        for item in obj:
            _check_json_depth_and_scalars(item, depth + 1)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError("non-string dict key")
            _check_json_depth_and_scalars(v, depth + 1)
        return
    raise ValueError(f"unsupported JSON value type: {type(obj).__name__}")


def _canonical_json_bytes(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def compute_rows_sha256(table: Dict[str, object]) -> str:
    payload = {
        "inputs": table.get("inputs"),
        "rules": table.get("rules"),
        "rows": table.get("rows"),
        "negative_controls": table.get("negative_controls"),
    }
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _matches_input_spec(val: object, spec: Dict[str, object]) -> bool:
    itype = spec.get("type")
    if spec.get("nullable") is True and val is None:
        return True
    if itype == "boolean":
        return isinstance(val, bool)
    if itype == "integer":
        return type(val) is int
    if itype == "number":
        return (type(val) is int or isinstance(val, float)) and not isinstance(val, bool) and math.isfinite(float(val))
    if itype == "string":
        return isinstance(val, str)
    if itype == "enum":
        vals = spec.get("values")
        if not isinstance(vals, list) or isinstance(val, bool):
            return False
        return any(type(val) is type(v) and val == v for v in vals)
    return False


def _validate_input_specs(inputs: object) -> Tuple[Dict[str, Dict[str, object]], List[str]]:
    errs: List[str] = []
    if not isinstance(inputs, dict) or not inputs:
        return {}, ["'inputs' must be a non-empty object"]
    clean: Dict[str, Dict[str, object]] = {}
    for name, spec in inputs.items():
        if not isinstance(name, str) or not ROW_ID_RE.match(name):
            errs.append(f"invalid input column name: {name!r}")
            continue
        if not isinstance(spec, dict):
            errs.append(f"input {name!r} spec must be an object")
            continue
        itype = spec.get("type")
        if itype not in ("boolean", "integer", "number", "string", "enum"):
            errs.append(f"input {name!r} has unsupported type {itype!r}")
            continue
        if itype == "enum":
            vals = spec.get("values")
            if not isinstance(vals, list) or not vals or not all(isinstance(x, (str, int)) and not isinstance(x, bool) for x in vals):
                errs.append(f"enum input {name!r} requires non-empty string/int 'values' list")
                continue
        clean[name] = spec
    return clean, errs


def validate_table_structure(
    repo_real: str,
    table_path: str,
    table: Dict[str, object],
    require_seal: bool = True,
) -> List[str]:
    errs: List[str] = []
    try:
        _check_json_depth_and_scalars(table)
    except ValueError as exc:
        return [str(exc)]

    if table.get("schema") != SCHEMA_ID:
        errs.append(f"schema must be {SCHEMA_ID!r}")

    comp = table.get("component")
    if not isinstance(comp, str) or not COMPONENT_RE.match(comp):
        errs.append("component must match ^[a-z0-9][a-z0-9_-]{0,63}$")
        comp = ""

    owns_raw = table.get("owns")
    owns_norm: List[str] = []
    if not isinstance(owns_raw, list) or not owns_raw:
        errs.append("'owns' must be a non-empty list of repo-relative source files")
    else:
        for item in owns_raw:
            try:
                norm_o = _validate_rel_repo_path(item, label="owns entry")
                full_o = _resolve_confined(repo_real, norm_o, label="owns entry")
                _read_confined_regular_text(full_o)
                owns_norm.append(norm_o)
            except ValueError as exc:
                errs.append(str(exc))

    test_raw = table.get("test_file")
    test_text = ""
    if not isinstance(test_raw, str) or not test_raw.strip():
        errs.append("'test_file' is required")
    else:
        try:
            norm_t = _validate_rel_repo_path(test_raw, label="test_file")
            if norm_t in owns_norm:
                errs.append(f"test_file {norm_t!r} must not also appear in 'owns'")
            full_t = _resolve_confined(repo_real, norm_t, label="test_file")
            test_text = _read_confined_regular_text(full_t)
        except ValueError as exc:
            errs.append(str(exc))

    input_specs, in_errs = _validate_input_specs(table.get("inputs"))
    errs.extend(in_errs)

    rules_raw = table.get("rules")
    rules_map: Dict[str, Dict[str, object]] = {}
    if not isinstance(rules_raw, dict) or not rules_raw:
        errs.append("'rules' must be a non-empty object")
    else:
        for rid, rspec in rules_raw.items():
            if not isinstance(rid, str) or not ROW_ID_RE.match(rid):
                errs.append(f"invalid rule id: {rid!r}")
                continue
            if not isinstance(rspec, dict):
                errs.append(f"rule {rid!r} must be an object")
                continue
            if not isinstance(rspec.get("description"), str) or not str(rspec.get("description")).strip():
                errs.append(f"rule {rid!r} requires non-empty 'description'")
            if not isinstance(rspec.get("source"), str) or not str(rspec.get("source")).strip():
                errs.append(f"rule {rid!r} requires non-empty 'source'")
            if not isinstance(rspec.get("source_is_code_only"), bool):
                errs.append(f"rule {rid!r} requires boolean 'source_is_code_only'")
            rules_map[rid] = rspec

    rows_raw = table.get("rows")
    seen_row_ids: Set[str] = set()
    rows_by_when: Dict[bytes, object] = {}
    covered_rules: Set[str] = set()
    has_known_violation = False

    if not isinstance(rows_raw, list) or not rows_raw:
        errs.append("'rows' must be a non-empty list")
    elif len(rows_raw) > MAX_ROWS:
        errs.append(f"'rows' exceeds MAX_ROWS ({MAX_ROWS})")
    else:
        for idx, row in enumerate(rows_raw):
            if not isinstance(row, dict):
                errs.append(f"row #{idx} must be an object")
                continue
            rowid = row.get("id")
            if not isinstance(rowid, str) or not ROW_ID_RE.match(rowid):
                errs.append(f"row #{idx} has invalid 'id': {rowid!r}")
                continue
            if rowid in seen_row_ids:
                errs.append(f"duplicate row id: {rowid!r}")
            seen_row_ids.add(rowid)

            rule_id = row.get("rule")
            if not isinstance(rule_id, str) or rule_id not in rules_map:
                errs.append(f"row {rowid!r} references unknown rule {rule_id!r}")
            else:
                covered_rules.add(rule_id)

            when_obj = row.get("when")
            if not isinstance(when_obj, dict):
                errs.append(f"row {rowid!r} requires object 'when'")
            elif input_specs:
                if set(when_obj.keys()) != set(input_specs.keys()):
                    errs.append(f"row {rowid!r} 'when' keys {sorted(when_obj.keys())} != inputs {sorted(input_specs.keys())}")
                else:
                    for col, spec in input_specs.items():
                        if not _matches_input_spec(when_obj[col], spec):
                            errs.append(f"row {rowid!r} column {col!r} value {when_obj[col]!r} violates input spec")

            expect_obj = row.get("expect")
            if not isinstance(expect_obj, dict) or not expect_obj:
                errs.append(f"row {rowid!r} requires non-empty object 'expect'")

            if isinstance(when_obj, dict) and isinstance(expect_obj, dict):
                wbytes = _canonical_json_bytes(when_obj)
                ebytes = _canonical_json_bytes(expect_obj)
                if wbytes in rows_by_when and rows_by_when[wbytes] != ebytes:
                    errs.append(f"row {rowid!r} has conflicting 'expect' for identical 'when'")
                rows_by_when[wbytes] = ebytes

            sico = row.get("source_is_code_only")
            if not isinstance(sico, bool):
                errs.append(f"row {rowid!r} requires boolean 'source_is_code_only'")
            elif isinstance(rule_id, str) and rule_id in rules_map and rules_map[rule_id].get("source_is_code_only") is True and sico is False:
                errs.append(f"row {rowid!r} cannot set source_is_code_only=false under code-only rule {rule_id!r}")

            if "known_violation" in row and row["known_violation"] is not None:
                has_known_violation = True
                kv = row["known_violation"]
                if not isinstance(kv, dict):
                    errs.append(f"row {rowid!r} 'known_violation' must be an object")
                else:
                    ticket = kv.get("ticket")
                    finding = kv.get("finding")
                    ok_ticket = isinstance(ticket, str) and bool(ticket.strip())
                    ok_finding = isinstance(finding, str) and bool(finding.strip()) and _has_location(finding)
                    if not (ok_ticket or ok_finding):
                        errs.append(f"row {rowid!r} 'known_violation' requires non-empty 'ticket' or located 'finding'")
                    if sico is True and not ok_ticket:
                        errs.append(f"row {rowid!r} has source_is_code_only=true; 'known_violation' requires an external 'ticket'")

    for rid in sorted(rules_map.keys()):
        if rid not in covered_rules:
            errs.append(f"rule {rid!r} has 0 covering rows")

    # Negative controls check
    ncs = table.get("negative_controls")
    seen_nc_ids: Set[str] = set()
    if not isinstance(ncs, list) or not ncs:
        errs.append("'negative_controls' must be a non-empty list (>= 1 negative control required)")
    else:
        for idx, nc in enumerate(ncs):
            if not isinstance(nc, dict):
                errs.append(f"negative_control #{idx} must be an object")
                continue
            ncid = nc.get("id")
            if not isinstance(ncid, str) or not ROW_ID_RE.match(ncid):
                errs.append(f"negative_control #{idx} has invalid 'id': {ncid!r}")
                continue
            if ncid in seen_nc_ids:
                errs.append(f"duplicate negative_control id: {ncid!r}")
            seen_nc_ids.add(ncid)
            if nc.get("rule") not in rules_map:
                errs.append(f"negative_control {ncid!r} references unknown rule {nc.get('rule')!r}")
            nc_when = nc.get("when")
            nc_wrong = nc.get("wrong_expect")
            if not isinstance(nc_when, dict) or not isinstance(nc_wrong, dict) or not nc_wrong:
                errs.append(f"negative_control {ncid!r} requires 'when' and non-empty 'wrong_expect' objects")
                continue
            if input_specs:
                if set(nc_when.keys()) != set(input_specs.keys()):
                    errs.append(f"negative_control {ncid!r} 'when' keys mismatch 'inputs'")
                else:
                    for col, spec in input_specs.items():
                        if not _matches_input_spec(nc_when[col], spec):
                            errs.append(f"negative_control {ncid!r} column {col!r} violates input spec")
            wbytes = _canonical_json_bytes(nc_when)
            if wbytes in rows_by_when and _canonical_json_bytes(nc_wrong) == rows_by_when[wbytes]:
                errs.append(f"negative_control {ncid!r} 'wrong_expect' equals the expected output for 'when'")

    # Test binding & strict known_violation assertion check
    if test_text:
        tbase = os.path.basename(table_path)
        binds_table = (tbase in test_text) or (bool(comp) and comp in test_text)
        binds_all_rows = bool(seen_row_ids) and all(rid in test_text for rid in seen_row_ids)
        if not (binds_table or binds_all_rows):
            errs.append(f"test_file does not reference {tbase!r}, component {comp!r}, or all row IDs")
        if has_known_violation:
            # Strip comments before inspecting live-failure vs skip markers so comment text cannot spoof checks
            uncommented = re.sub(r"/\*.*?\*/", " ", test_text, flags=re.S)
            uncommented = re.sub(r"(?m)^\s*(?:#|//).*$", "", uncommented)
            has_strict_xfail = bool(
                (re.search(r"\bxfail\b", uncommented) and re.search(r"\bstrict\s*=\s*True\b", uncommented))
                or re.search(r"\b(?:it|test)\.fails\s*\(", uncommented)
                or re.search(r"\bpytest\.raises\s*\(", uncommented)
                or re.search(r"\.assertRaises\s*\(", uncommented)
            )
            if not has_strict_xfail:
                errs.append(
                    "table contains 'known_violation' rows, but test_file lacks strict live-failure assertion "
                    "(pytest.mark.xfail(strict=True), it.fails, test.fails, or pytest.raises)"
                )
            skip_rx = re.compile(
                r"(?:\bpytest\.(?:skip|mark\.skip|mark\.skipif)\b|@mark\.skip(?:if)?\b"
                r"|\bunittest\.skip(?:If|Unless)?\b|\.skipTest\s*\("
                r"|\b(?:it|test|describe)\.skip\s*\(|\b(?:xit|xtest|xdescribe)\s*\()"
            )
            if skip_rx.search(uncommented):
                errs.append("test_file uses skip marker alongside known_violation; known bugs must assert live failure, never skip")

    if require_seal:
        seal = table.get("rows_sha256")
        expected = compute_rows_sha256(table)
        if not isinstance(seal, str) or not SHA256_RE.match(seal):
            errs.append("missing or malformed 64-hex 'rows_sha256' seal")
        elif seal != expected:
            errs.append(f"rows_sha256 mismatch: expected {expected[:16]}..., found {seal[:16]}... (run 'seal' after updating tests)")

    return errs


def _discover_tables(repo_real: str, rel_dir: str, explicit_tables: List[str]) -> List[Tuple[str, str]]:
    """Return list of (repo_rel_posix_path, abs_path). Cleanly absent default dir -> []."""
    found: List[Tuple[str, str]] = []
    if explicit_tables:
        for raw_t in explicit_tables:
            p = pathlib.Path(raw_t)
            if p.is_absolute():
                abs_raw = os.path.abspath(str(p))
                if not _check_no_symlink_ancestors(abs_raw):
                    raise ValueError(f"symlinked table path refused: {raw_t}")
                # Canonicalize OS-level /var, /tmp, /etc -> /private/* after _check_no_symlink_ancestors passed
                parent_real = os.path.realpath(os.path.dirname(abs_raw))
                abs_t = os.path.join(parent_real, os.path.basename(abs_raw))
                if os.path.commonpath([repo_real, abs_t]) != repo_real or abs_t == repo_real:
                    raise ValueError(f"table path escapes repository root: {raw_t}")
                rel_t = _validate_rel_repo_path(os.path.relpath(abs_t, repo_real).replace(os.sep, "/"), label="table path")
            else:
                abs_t = _resolve_confined(repo_real, raw_t, label="table path")
                rel_t = _validate_rel_repo_path(raw_t, label="table path")
            found.append((rel_t, abs_t))
        return found

    norm_dir = _validate_rel_repo_path(rel_dir, label="--dir")
    target_dir = os.path.join(repo_real, *norm_dir.split("/"))
    if not os.path.lexists(target_dir):
        return []
    if not _check_no_symlink_ancestors(target_dir):
        raise ValueError(f"symlinked rule-table directory refused: {rel_dir}")
    dst = os.lstat(target_dir)
    if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
        raise ValueError(f"rule-table path is not a regular directory: {rel_dir}")

    for dirpath, dirnames, filenames in os.walk(target_dir, onerror=_walk_onerror):
        for dn in dirnames:
            if os.path.islink(os.path.join(dirpath, dn)):
                raise ValueError(f"symlinked subdirectory inside {rel_dir} refused: {dn}")
        for fn in sorted(filenames):
            if not fn.endswith(".table.json"):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, repo_real).replace(os.sep, "/")
            found.append((rel, full))
            if len(found) > MAX_TABLES:
                raise ValueError(f"exceeded MAX_TABLES ({MAX_TABLES}) in {rel_dir}")
    found.sort(key=lambda x: x[0])
    return found


def _atomic_write_confined(full_path: str, content: str) -> None:
    if not _check_no_symlink_ancestors(full_path):
        raise ValueError(f"refusing atomic write to symlinked path: {full_path}")
    if os.path.lexists(full_path):
        lst = os.lstat(full_path)
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            raise ValueError(f"refusing to overwrite non-regular file: {full_path}")
    parent = os.path.dirname(full_path)
    tmp = os.path.join(parent, f".tmp-rts-{os.getpid()}-{os.urandom(6).hex()}.part")
    data = content.encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        while data:
            written = os.write(fd, data)
            data = data[written:]
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.close(fd)
    os.chmod(tmp, 0o644)
    if os.path.lexists(full_path) and stat.S_ISLNK(os.lstat(full_path).st_mode):
        os.unlink(tmp)
        raise ValueError(f"symlink planted before replace: {full_path}")
    try:
        os.replace(tmp, full_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _git_clean_run(repo_real: str, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB_GIT_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
    proc = subprocess.run(
        ["git", "-C", repo_real, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        check=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=20,
    )
    return proc.stdout.decode("utf-8", "replace")


def cmd_check(args: argparse.Namespace) -> int:
    repo_real = _validate_repo_root(args.repo)
    tables = _discover_tables(repo_real, args.dir, args.table or [])
    results = []
    any_failed = False
    for rel_t, abs_t in tables:
        raw_text = _read_confined_regular_text(abs_t)
        try:
            data = _strict_json_loads(raw_text)
        except ValueError as exc:
            any_failed = True
            results.append({"table": rel_t, "ok": False, "errors": [f"invalid JSON: {exc}"]})
            continue
        if not isinstance(data, dict):
            any_failed = True
            results.append({"table": rel_t, "ok": False, "errors": ["top-level JSON value must be an object"]})
            continue
        errs = validate_table_structure(repo_real, rel_t, data, require_seal=True)
        if errs:
            any_failed = True
        results.append({"table": rel_t, "component": data.get("component", ""), "ok": not errs, "errors": errs})

    payload = {"schema_version": 1, "checked": len(results), "ok": not any_failed, "tables": results}
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        if not results:
            print("rule-table-sync check: 0 tables (clean)")
        for r in results:
            status = "OK" if r["ok"] else "FAIL"
            print(f"{status} {r['table']}")
            for e in r["errors"]:
                print(f"  - {e}", file=sys.stderr)
    return 1 if any_failed else 0


def cmd_seal(args: argparse.Namespace) -> int:
    repo_real = _validate_repo_root(args.repo)
    tables = _discover_tables(repo_real, "audit/rules", args.files)
    for rel_t, abs_t in tables:
        raw_text = _read_confined_regular_text(abs_t)
        data = _strict_json_loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError(f"{rel_t}: top-level JSON must be an object")
        errs = validate_table_structure(repo_real, rel_t, data, require_seal=False)
        if errs:
            for e in errs:
                print(f"{rel_t}: {e}", file=sys.stderr)
            return 1
        data["rows_sha256"] = compute_rows_sha256(data)
        _atomic_write_confined(abs_t, json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
        print(f"sealed {rel_t} rows_sha256={data['rows_sha256']}")
    return 0


def cmd_impact(args: argparse.Namespace) -> int:
    repo_real = _validate_repo_root(args.repo)
    tables = _discover_tables(repo_real, args.dir, [])
    if args.staged:
        diff_out = _git_clean_run(repo_real, "diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "--")
        decl_source = ""
    elif args.worktree:
        diff_out = _git_clean_run(repo_real, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "HEAD", "--")
        decl_source = ""
    else:
        base_ref = args.base or "origin/main"
        if base_ref.startswith("-") or any(c.isspace() or ord(c) < 0x20 for c in base_ref) or ".." in base_ref or "@{" in base_ref:
            raise ValueError(f"invalid or unsafe --base ref: {base_ref!r}")
        base_commit = _git_clean_run(repo_real, "rev-parse", "--verify", "-q", "--end-of-options", f"{base_ref}^{{commit}}").strip()
        mb = _git_clean_run(repo_real, "merge-base", base_commit, "HEAD").strip()
        diff_out = _git_clean_run(repo_real, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-only", "-z", f"{mb}..HEAD", "--")
        decl_source = _git_clean_run(repo_real, "log", "--format=%B", f"{mb}..HEAD", "--") if args.allow_declarations else ""

    changed = {p for p in diff_out.split("\0") if p}
    waived_components: Dict[str, str] = {}
    if args.allow_declarations:
        extra_decl = ""
        if args.declarations_file:
            df_raw = str(args.declarations_file)
            if os.path.isabs(df_raw):
                abs_df = os.path.abspath(df_raw)
                if not _check_no_symlink_ancestors(abs_df):
                    raise ValueError(f"symlinked --declarations-file refused: {df_raw}")
                df_abs = os.path.join(os.path.realpath(os.path.dirname(abs_df)), os.path.basename(abs_df))
                if os.path.commonpath([repo_real, df_abs]) != repo_real or df_abs == repo_real:
                    raise ValueError(f"--declarations-file escapes repository root: {df_raw}")
            else:
                df_abs = _resolve_confined(repo_real, df_raw, label="--declarations-file")
            extra_decl = _read_confined_regular_text(df_abs)
        for m in IMPACT_DECL_RE.finditer(decl_source + "\n" + extra_decl):
            waived_components[m.group(1)] = m.group(2).strip()

    impacts = []
    unaddressed = 0
    for rel_t, abs_t in tables:
        data = _strict_json_loads(_read_confined_regular_text(abs_t))
        if not isinstance(data, dict):
            raise ValueError(f"{rel_t}: top-level JSON must be an object")
        _check_json_depth_and_scalars(data)
        comp = data.get("component")
        owns_raw = data.get("owns")
        if not isinstance(comp, str) or not COMPONENT_RE.match(comp) or not isinstance(owns_raw, list) or not owns_raw:
            raise ValueError(f"{rel_t}: invalid component or owns schema")
        owns = [_validate_rel_repo_path(o, label="owns") for o in owns_raw]
        touched_owns = sorted(o for o in owns if o in changed)
        if not touched_owns:
            continue
        table_updated = rel_t in changed
        waiver_reason = waived_components.get(comp)
        ok = table_updated or (waiver_reason is not None)
        if not ok:
            unaddressed += 1
        impacts.append(
            {
                "component": comp,
                "table": rel_t,
                "touched_owns": touched_owns,
                "table_updated": table_updated,
                "waived_reason": waiver_reason,
                "ok": ok,
            }
        )

    payload = {"schema_version": 1, "ok": unaddressed == 0, "unaddressed": unaddressed, "impacts": impacts}
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        if not impacts:
            print("rule-table-sync impact: 0 owned components touched (clean)")
        for imp in impacts:
            st = "OK" if imp["ok"] else "STALE"
            print(f"{st} component={imp['component']} table={imp['table']} touched={','.join(imp['touched_owns'])}")
    if unaddressed > 0 and not args.warn_only:
        return 1
    return 0


def selfcheck() -> int:
    orig_tm = os.environ.get("SM_TEAM_MODE")
    os.environ["SM_TEAM_MODE"] = "0"
    try:
        with tempfile.TemporaryDirectory(prefix="rule-table-sync-selfcheck-") as tmp:
            repo = pathlib.Path(tmp) / "repo"
            repo.mkdir()
            g = lambda *a: subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            g("init", "-q", "-b", "main")
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "audit" / "rules").mkdir(parents=True)

            (repo / "src" / "shipping.py").write_text(
                "def shipping_fee(dest, subtotal):\n    return 0 if (dest == 'domestic' and subtotal > 50) else 5\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_shipping_table.py").write_text(
                "import pytest\n# Pins shipping-fee (shipping.table.json)\n"
                "@pytest.mark.xfail(strict=True, reason='SHOP-142')\n"
                "def test_dom_50_known_bug():\n    assert False\n",
                encoding="utf-8",
            )

            table_file = repo / "audit" / "rules" / "shipping.table.json"
            sample = {
                "schema": "rule-table@1",
                "component": "shipping-fee",
                "owns": ["src/shipping.py"],
                "test_file": "tests/test_shipping_table.py",
                "inputs": {
                    "destination": {"type": "enum", "values": ["domestic", "international"]},
                    "subtotal": {"type": "number"},
                },
                "rules": {
                    "R1-std": {
                        "description": "Domestic below 50 pays 5.",
                        "source": "docs/pricing.md#s1",
                        "source_is_code_only": False,
                    },
                    "R2-free": {
                        "description": "Domestic >= 50 is free.",
                        "source": "docs/pricing.md#s2",
                        "source_is_code_only": False,
                    },
                },
                "rows": [
                    {
                        "id": "dom-49",
                        "rule": "R1-std",
                        "when": {"destination": "domestic", "subtotal": 49},
                        "expect": {"fee": 5},
                        "source_is_code_only": False,
                    },
                    {
                        "id": "dom-50-bug",
                        "rule": "R2-free",
                        "when": {"destination": "domestic", "subtotal": 50},
                        "expect": {"fee": 0},
                        "source_is_code_only": False,
                        "known_violation": {"ticket": "SHOP-142"},
                    },
                ],
                "negative_controls": [
                    {
                        "id": "nc-dom-49-wrong-fee",
                        "rule": "R1-std",
                        "when": {"destination": "domestic", "subtotal": 49},
                        "wrong_expect": {"fee": 0},
                    }
                ],
            }
            table_file.write_text(json.dumps(sample, indent=2) + "\n", encoding="utf-8")

            # 1. Unsealed table fails check -> seal succeeds -> check passes
            assert main(["check", "--repo", str(repo)]) == 1
            assert main(["seal", "--repo", str(repo), "audit/rules/shipping.table.json"]) == 0
            assert main(["check", "--repo", str(repo)]) == 0

            # 2. Tampering with a row breaks rows_sha256 seal
            tampered = json.loads(table_file.read_text(encoding="utf-8"))
            tampered["rows"][0]["expect"]["fee"] = 9
            table_file.write_text(json.dumps(tampered, indent=2) + "\n", encoding="utf-8")
            assert main(["check", "--repo", str(repo)]) == 1
            assert main(["seal", "--repo", str(repo), "audit/rules/shipping.table.json"]) == 0

            # 3. Impact gate: modifying src/shipping.py without updating shipping.table.json fails closed
            g("add", ".")
            g("commit", "-qm", "baseline")
            base_sha = g("rev-parse", "HEAD")

            (repo / "src" / "shipping.py").write_text(
                "def shipping_fee(dest, subtotal):\n    return 0 if (dest == 'domestic' and subtotal >= 50) else 5\n",
                encoding="utf-8",
            )
            g("add", "src/shipping.py")
            g("commit", "-qm", "change shipping without table\n\nRule-Table-Impact: none (shipping-fee): internal refactor")
            # By default (CI safe), commit-message declaration does NOT bypass impact!
            assert main(["impact", "--repo", str(repo), "--base", base_sha]) == 1
            # Explicit local --allow-declarations honors the declaration
            assert main(["impact", "--repo", str(repo), "--base", base_sha, "--allow-declarations"]) == 0

            # 4. Reject skip marker on known_violation and reject symlinked table
            (repo / "tests" / "test_shipping_table.py").write_text(
                "import pytest\n# shipping-fee\n@pytest.mark.xfail(strict=True)\n@pytest.mark.skip(reason='lazy')\ndef test_x(): pass\n",
                encoding="utf-8",
            )
            assert main(["check", "--repo", str(repo)]) == 1

            ext = pathlib.Path(tmp) / "outside.table.json"
            ext.write_text("{}", encoding="utf-8")
            os.symlink(str(ext), str(repo / "audit" / "rules" / "evil.table.json"))
            assert main(["check", "--repo", str(repo)]) != 0

        print("OK (rule-table-sync selfcheck)")
        return 0
    finally:
        if orig_tm is None:
            os.environ.pop("SM_TEAM_MODE", None)
        else:
            os.environ["SM_TEAM_MODE"] = orig_tm


def main(argv: Optional[List[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw in (["selfcheck"], ["--selfcheck"]):
        return selfcheck()

    parser = argparse.ArgumentParser(description="Verify and seal rule-table@1 boundary/decision specifications.")
    parser.add_argument("--selfcheck", action="store_true", help="run hermetic selfcheck")
    sub = parser.add_subparsers(dest="cmd")

    p_chk = sub.add_parser("check")
    p_chk.add_argument("--repo", default=".")
    p_chk.add_argument("--dir", default="audit/rules")
    p_chk.add_argument("--table", action="append", default=[])
    p_chk.add_argument("--json", action="store_true")

    p_seal = sub.add_parser("seal")
    p_seal.add_argument("--repo", default=".")
    p_seal.add_argument("files", nargs="+")

    p_imp = sub.add_parser("impact")
    p_imp.add_argument("--repo", default=".")
    p_imp.add_argument("--dir", default="audit/rules")
    grp = p_imp.add_mutually_exclusive_group()
    grp.add_argument("--base")
    grp.add_argument("--staged", action="store_true")
    grp.add_argument("--worktree", action="store_true")
    p_imp.add_argument("--allow-declarations", action="store_true")
    p_imp.add_argument("--declarations-file")
    p_imp.add_argument("--warn-only", action="store_true")
    p_imp.add_argument("--json", action="store_true")

    sub.add_parser("selfcheck")
    args = parser.parse_args(raw)

    if args.selfcheck or args.cmd == "selfcheck":
        return selfcheck()
    if not args.cmd:
        parser.print_usage(sys.stderr)
        return 2

    try:
        _validate_team_mode()
        if args.cmd == "check":
            return cmd_check(args)
        if args.cmd == "seal":
            return cmd_seal(args)
        if args.cmd == "impact":
            return cmd_impact(args)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        print(f"rule-table-sync: ERROR: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
