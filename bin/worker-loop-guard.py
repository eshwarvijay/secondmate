#!/usr/bin/env python3
"""worker-loop-guard.py -- 5-layer deterministic intra-worker tool-loop & error-streak detector.

Layers:
  1. burst_cap         -- single-turn tool burst cap (default >50 calls/turn -> stop before dispatch)
  2. canonical_repeat  -- consecutive identical (tool, canonical_args) cap (steer at 5, stop at 20)
  3. per_op_budget     -- per-tool call budget (2 warning/steer rounds with guidance, then stop)
  4. stale_call_abab   -- label-stripped cyrb53 + SHA-256 result-hash A-B-A-B stale-call detector
                          with 0.1 decimal rounding, novel_results epoch counter, and compaction awareness
  5. tool_error_streak -- number-masked error signature streak (injects '[Repeated failure]' at strike 3,
                          resets uninterrupted streak if a sibling tool succeeds, stops at 20 or >2 unknown tools)

Exit codes (CLI):
  0  ok (continue)
  5  steer / inject warning guidance (non-fatal intervention)
  3  hard stop (loop / error-streak cap exceeded)
  2  usage / state error
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import tempfile
from typing import Dict, Iterable, List, Optional, Set, Tuple

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_STOP = 3
EXIT_STEER = 5

ACTION_ARG_KEYS = frozenset({
    "command", "cmd", "argv", "code", "path", "file_path", "notebook_path",
    "pattern", "query", "url", "script", "target",
})
LABEL_ARG_KEYS = frozenset({
    "description", "reasoning", "explanation", "label", "thought",
    "why", "note", "summary", "toolSummary", "title",
})
MUTATING_TOOLS = frozenset({
    "edit", "write", "edit_file", "write_file", "multi_edit",
    "notebook_edit", "NotebookEdit", "Edit", "Write", "MultiEdit",
})

_DECIMAL_WOBBLE_RE = re.compile(r"\b(\d+)\.(\d{2,})\b")
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{6,}\b")
_DIGITS_RE = re.compile(r"\d+")


def _imul32(a: int, b: int) -> int:
    return ((a & 0xFFFFFFFF) * (b & 0xFFFFFFFF)) & 0xFFFFFFFF


def cyrb53(text: str, seed: int = 0) -> int:
    """Deterministic 53-bit hash matching LobeHub's cyrb53 implementation."""
    h1 = (0xDEADBEEF ^ seed) & 0xFFFFFFFF
    h2 = (0x41C6CE57 ^ seed) & 0xFFFFFFFF
    for ch in text:
        code = ord(ch)
        h1 = _imul32(h1 ^ code, 2654435761)
        h2 = _imul32(h2 ^ code, 1597334677)
    h1 = (_imul32(h1 ^ (h1 >> 16), 2246822507) ^ _imul32(h2 ^ (h2 >> 13), 3266489909)) & 0xFFFFFFFF
    h2 = (_imul32(h2 ^ (h2 >> 16), 2246822507) ^ _imul32(h1 ^ (h1 >> 13), 3266489909)) & 0xFFFFFFFF
    return ((h2 & 0x1FFFFF) << 32) | h1


def drop_label_arguments(args: object) -> object:
    """Strip LLM-authored commentary/numbered labels (e.g. 'retry (36)') when concrete action keys exist."""
    if not isinstance(args, dict):
        return args
    has_action_key = any(k in args and args[k] not in (None, "") for k in ACTION_ARG_KEYS)
    cleaned = {}
    for k, v in sorted(args.items()):
        if has_action_key and k in LABEL_ARG_KEYS:
            continue
        cleaned[k] = drop_label_arguments(v) if isinstance(v, dict) else v
    return cleaned


def round_decimals(text: str) -> str:
    """Round multi-digit decimals (e.g. 0.1625 -> 0.2) to absorb timing/score jitter while keeping integers intact."""
    if not text:
        return ""

    def _repl(m: re.Match[str]) -> str:
        try:
            val = float(m.group(0))
            return f"{val:.1f}"
        except ValueError:
            return m.group(0)

    return _DECIMAL_WOBBLE_RE.sub(_repl, text)


def call_signature(tool_name: str, args: object, strip_labels: bool = True) -> str:
    payload_args = drop_label_arguments(args) if strip_labels else args
    canon = json.dumps([tool_name, payload_args], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    c53 = cyrb53(canon)
    sha = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:12]
    return f"{c53:014x}-{sha}"


def result_signature(result_text: str) -> str:
    norm = round_decimals((result_text or "").replace("\r\n", "\n").strip())
    c53 = cyrb53(norm)
    sha = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    return f"{c53:014x}-{sha}"


def normalize_tool_error(error_text: str) -> str:
    """Mask timestamps, hex addresses, and numbers (/\\d+/g -> '#') to group repeated failures."""
    if not error_text:
        return ""
    s = _ISO_TS_RE.sub("<ts>", error_text.strip())
    s = _HEX_ADDR_RE.sub("<addr>", s)
    s = _DIGITS_RE.sub("#", s)
    s = re.sub(r"\s+", " ", s)
    return s[:240]


def default_state() -> Dict[str, object]:
    return {
        "schema_version": 1,
        "turns": 0,
        "last_canonical_sig": "",
        "canonical_repeat_count": 0,
        "op_counts": {},
        "over_budget_rounds": {},
        "novel_results": 0,
        "seen_pairs": [],
        "stale_table": {},
        "recent_stale_sigs": [],
        "last_error_sig": "",
        "same_error_streak": 0,
        "uninterrupted_error_turns": 0,
        "unresolved_tool_streak": 0,
    }


def load_guard_state(path: Optional[str]) -> Dict[str, object]:
    if not path:
        return default_state()
    p = pathlib.Path(path)
    try:
        lst = os.lstat(str(p))
    except FileNotFoundError:
        return default_state()
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise ValueError(f"refusing symlink or non-regular guard state file: {p}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(p), flags)
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("guard state must be a JSON object")
    st = default_state()
    st.update(data)
    return st


def save_guard_state(path: Optional[str], state: Dict[str, object]) -> None:
    if not path:
        return
    p = pathlib.Path(path)
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.path.lexists(str(p)):
        lst = os.lstat(str(p))
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            raise ValueError(f"refusing to overwrite symlink/non-regular state file: {p}")
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".tmp-wguard-")
    try:
        os.chmod(tmp, 0o600)
        raw = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(p))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def mark_compacted(state: Dict[str, object]) -> Dict[str, object]:
    """Mark previously seen tool results as compacted out of context so legitimate re-reads aren't penalized."""
    table = state.get("stale_table")
    if isinstance(table, dict):
        for entry in table.values():
            if isinstance(entry, dict):
                entry["compacted"] = True
    state["recent_stale_sigs"] = []
    return state


def evaluate_turn(
    state: Dict[str, object],
    tool_calls: List[Dict[str, object]],
    *,
    burst_cap: int = 50,
    steer_repeat: int = 5,
    repeat_cap: int = 20,
    default_op_budget: int = 40,
    op_budgets: Optional[Dict[str, int]] = None,
    stale_warn_hits: int = 2,
    stale_stop_hits: int = 20,
    error_warn_streak: int = 3,
    error_stop_turns: int = 20,
    known_tools: Optional[Iterable[str]] = None,
) -> Dict[str, object]:
    """Evaluate a worker turn (pre-dispatch + post-result when results are present) across all 5 layers."""
    if not isinstance(tool_calls, list) or not all(isinstance(c, dict) for c in tool_calls):
        raise ValueError("tool_calls must be a JSON array of call objects")
    state["turns"] = int(state.get("turns", 0)) + 1
    known_set: Optional[Set[str]] = set(known_tools) if known_tools is not None else None
    budgets = dict(op_budgets or {})

    # --- Layer 1: Single-Turn Burst Cap ---
    if len(tool_calls) > burst_cap:
        return {
            "action": "stop",
            "exit_code": EXIT_STOP,
            "layer": "burst_cap",
            "reason": f"single-turn tool burst ({len(tool_calls)}) exceeded burst_cap ({burst_cap})",
            "inject_guidance": "",
            "state": state,
        }

    interventions: List[Tuple[int, str, str, str]] = []  # (exit_code, layer, reason, guidance)
    op_counts: Dict[str, int] = dict(state.get("op_counts") or {})
    over_rounds: Dict[str, int] = dict(state.get("over_budget_rounds") or {})
    seen_pairs: Set[str] = set(state.get("seen_pairs") or [])
    stale_table: Dict[str, Dict[str, object]] = dict(state.get("stale_table") or {})
    recent_stale_sigs: List[str] = list(state.get("recent_stale_sigs") or [])

    any_success_in_turn = False
    turn_error_sigs: List[str] = []
    over_budget_tools_this_turn: Set[str] = set()

    for call in tool_calls:
        tname = str(call.get("tool") or call.get("name") or "")
        targs = call.get("args") if "args" in call else call.get("arguments", {})

        # Unresolved / hallucinated tool check (part of Layer 5)
        is_unresolved = bool(call.get("unresolved_tool")) or (known_set is not None and tname not in known_set) or not tname.strip("_")
        if is_unresolved:
            state["unresolved_tool_streak"] = int(state.get("unresolved_tool_streak", 0)) + 1
            if int(state["unresolved_tool_streak"]) > 2:
                interventions.append((
                    EXIT_STOP,
                    "tool_error_streak",
                    f"unresolved tool name {tname!r} repeated >2 times",
                    "",
                ))
        else:
            state["unresolved_tool_streak"] = 0

        # --- Layer 2: Canonical Repeat Cap (exact args incl. labels) ---
        exact_sig = call_signature(tname, targs, strip_labels=False)
        if exact_sig == state.get("last_canonical_sig"):
            state["canonical_repeat_count"] = int(state.get("canonical_repeat_count", 0)) + 1
        else:
            state["last_canonical_sig"] = exact_sig
            state["canonical_repeat_count"] = 1
        rep_n = int(state["canonical_repeat_count"])
        if rep_n >= repeat_cap:
            interventions.append((
                EXIT_STOP,
                "canonical_repeat",
                f"identical tool call '{tname}' repeated {rep_n}x (cap {repeat_cap})",
                "",
            ))
        elif rep_n >= steer_repeat:
            interventions.append((
                EXIT_STEER,
                "canonical_repeat",
                f"identical tool call '{tname}' repeated {rep_n}x",
                f"[Loop warning] You have called '{tname}' with identical arguments {rep_n} times in a row. Stop polling and proceed with existing evidence.",
            ))

        # --- Layer 3: Per-Operation Call Budget ---
        op_counts[tname] = op_counts.get(tname, 0) + 1
        t_budget = budgets.get(tname, default_op_budget)
        if op_counts[tname] > t_budget:
            over_budget_tools_this_turn.add(tname)

        # --- Layer 4 & 5 (Result-bearing calls) ---
        has_result = "result" in call or "output" in call or "error" in call or "is_error" in call
        if not has_result:
            continue

        is_err = bool(call.get("is_error")) or bool(call.get("error"))
        raw_out = str(call.get("error") if is_err and call.get("error") is not None else call.get("result", call.get("output", "")))

        if is_err:
            esig = normalize_tool_error(raw_out) or f"<empty_error:{tname or 'unknown'}>"
            turn_error_sigs.append(esig)
        else:
            any_success_in_turn = True
            if tname in MUTATING_TOOLS:
                state["novel_results"] = int(state.get("novel_results", 0)) + 1
                seen_pairs.clear()
                stale_table.clear()
                recent_stale_sigs.clear()
                continue

            stripped_sig = call_signature(tname, targs, strip_labels=True)
            res_hash = result_signature(raw_out)
            pair_key = f"{stripped_sig}:{res_hash}"
            prev_entry = stale_table.get(stripped_sig)

            if pair_key not in seen_pairs:
                seen_pairs.add(pair_key)
                state["novel_results"] = int(state.get("novel_results", 0)) + 1
                stale_table[stripped_sig] = {
                    "result_hash": res_hash,
                    "last_novel_epoch": int(state["novel_results"]),
                    "stale_hits": 0,
                    "compacted": False,
                }
                recent_stale_sigs.append(stripped_sig)
                if len(recent_stale_sigs) > 8:
                    recent_stale_sigs = recent_stale_sigs[-8:]
            elif isinstance(prev_entry, dict) and prev_entry.get("compacted") is True:
                # Prior result was compacted away: legitimate re-read restores visibility without penalty
                prev_entry["compacted"] = False
                prev_entry["result_hash"] = res_hash
                prev_entry["last_novel_epoch"] = int(state.get("novel_results", 0))
                prev_entry["stale_hits"] = 0
            else:
                cur_epoch = int(state.get("novel_results", 0))
                last_epoch = int((prev_entry or {}).get("last_novel_epoch", cur_epoch))
                if cur_epoch - last_epoch > 2:
                    # >=3 novel non-mutating tool results arrived since prior call: refresh baseline, 0 stale penalty
                    stale_table[stripped_sig] = {
                        "result_hash": res_hash,
                        "last_novel_epoch": cur_epoch,
                        "stale_hits": 0,
                        "compacted": False,
                    }
                    recent_stale_sigs.append(stripped_sig)
                    if len(recent_stale_sigs) > 8:
                        recent_stale_sigs = recent_stale_sigs[-8:]
                    continue
                hits = int((prev_entry or {}).get("stale_hits", 0)) + 1
                stale_table[stripped_sig] = {
                    "result_hash": res_hash,
                    "last_novel_epoch": cur_epoch,
                    "stale_hits": hits,
                    "compacted": False,
                }
                recent_stale_sigs.append(stripped_sig)
                if len(recent_stale_sigs) > 8:
                    recent_stale_sigs = recent_stale_sigs[-8:]

                # Detect A-B-A-B alternation (both A and B now stale) or direct stale repeat with zero novel progress
                is_abab = (
                    len(recent_stale_sigs) >= 4
                    and recent_stale_sigs[-4] == recent_stale_sigs[-2]
                    and recent_stale_sigs[-3] == recent_stale_sigs[-1]
                    and recent_stale_sigs[-4] != recent_stale_sigs[-3]
                    and int((stale_table.get(recent_stale_sigs[-2]) or {}).get("stale_hits", 0)) >= 1
                    and int((stale_table.get(recent_stale_sigs[-1]) or {}).get("stale_hits", 0)) >= 1
                )
                if hits >= stale_stop_hits:
                    interventions.append((
                        EXIT_STOP,
                        "stale_call_abab",
                        f"stale tool call '{tname}' returned identical result hash {hits}x with no novel progress",
                        "",
                    ))
                elif is_abab or hits >= stale_warn_hits:
                    kind_desc = "A-B-A-B alternating stale loop" if is_abab else f"stale repeat ({hits}x)"
                    interventions.append((
                        EXIT_STEER,
                        "stale_call_abab",
                        f"{kind_desc} on '{tname}' (result hash unchanged)",
                        f"[Stale tool loop] '{tname}' returned the exact same content already in context ({kind_desc}). Do not re-read unchanged files; synthesize or edit now.",
                    ))

    # Finalize Layer 3 per-turn over-budget rounds
    for tname in sorted(over_budget_tools_this_turn):
        over_rounds[tname] = over_rounds.get(tname, 0) + 1
        t_budget = budgets.get(tname, default_op_budget)
        if over_rounds[tname] > 2:
            interventions.append((
                EXIT_STOP,
                "per_op_budget",
                f"tool '{tname}' exceeded operation budget ({op_counts[tname]}/{t_budget}) for >2 rounds",
                "",
            ))
        else:
            interventions.append((
                EXIT_STEER,
                "per_op_budget",
                f"tool '{tname}' exceeded operation budget ({op_counts[tname]}/{t_budget}), warning {over_rounds[tname]}/2",
                f"[Tool budget warning] '{tname}' has been called {op_counts[tname]} times (budget {t_budget}). Answer or act now using the results you already have.",
            ))

    # Finalize Layer 5 error streak across the turn
    if turn_error_sigs:
        for esig in turn_error_sigs:
            if esig == state.get("last_error_sig"):
                state["same_error_streak"] = int(state.get("same_error_streak", 0)) + 1
            else:
                state["last_error_sig"] = esig
                state["same_error_streak"] = 1

        if any_success_in_turn:
            state["uninterrupted_error_turns"] = 0
        else:
            state["uninterrupted_error_turns"] = int(state.get("uninterrupted_error_turns", 0)) + 1

        streak = int(state.get("same_error_streak", 0))
        uninterrupted = int(state.get("uninterrupted_error_turns", 0))
        if uninterrupted >= error_stop_turns:
            interventions.append((
                EXIT_STOP,
                "tool_error_streak",
                f"{uninterrupted} uninterrupted error turns (cap {error_stop_turns})",
                "",
            ))
        elif streak >= error_warn_streak:
            masked = state.get("last_error_sig", "")
            interventions.append((
                EXIT_STEER,
                "tool_error_streak",
                f"same normalized error repeated {streak}x: {masked}",
                f"[Repeated failure] The same normalized error has occurred {streak} consecutive times (`{masked}`). Stop retrying variations of the failing call; inspect the root cause or change approach.",
            ))
    elif any_success_in_turn:
        state["uninterrupted_error_turns"] = 0
        state["same_error_streak"] = 0
        state["last_error_sig"] = ""

    state["op_counts"] = op_counts
    state["over_budget_rounds"] = over_rounds
    state["seen_pairs"] = sorted(seen_pairs)[-500:]
    state["stale_table"] = stale_table
    state["recent_stale_sigs"] = recent_stale_sigs

    # Arbitrate: any EXIT_STOP wins over EXIT_STEER
    stops = [x for x in interventions if x[0] == EXIT_STOP]
    if stops:
        code, layer, reason, _ = stops[0]
        return {
            "action": "stop",
            "exit_code": code,
            "layer": layer,
            "reason": reason,
            "inject_guidance": "",
            "state": state,
        }
    steers = [x for x in interventions if x[0] == EXIT_STEER]
    if steers:
        code, layer, reason, guidance = steers[0]
        all_guidance = "\n".join(dict.fromkeys(x[3] for x in steers if x[3]))
        return {
            "action": "steer",
            "exit_code": code,
            "layer": layer,
            "reason": reason,
            "inject_guidance": all_guidance or guidance,
            "state": state,
        }
    return {
        "action": "continue",
        "exit_code": EXIT_OK,
        "layer": "none",
        "reason": "ok",
        "inject_guidance": "",
        "state": state,
    }


def _selfcheck() -> int:
    td = tempfile.mkdtemp(prefix="wloop-guard-sc-")
    try:
        sfile = os.path.join(td, "guard.json")

        # 1. Layer 1: Burst cap (>50 tool calls in a single turn -> stop before dispatch)
        st = default_state()
        burst_calls = [{"tool": "read", "args": {"path": f"f{i}.py"}} for i in range(51)]
        res = evaluate_turn(st, burst_calls, burst_cap=50)
        assert res["exit_code"] == EXIT_STOP and res["layer"] == "burst_cap", res

        # 2. Layer 2: Canonical repeat cap (20 identical calls -> stop)
        st = default_state()
        for _ in range(4):
            r = evaluate_turn(st, [{"tool": "grep", "args": {"pattern": "TODO"}}])
            assert r["exit_code"] == EXIT_OK
        r5 = evaluate_turn(st, [{"tool": "grep", "args": {"pattern": "TODO"}}])
        assert r5["exit_code"] == EXIT_STEER and r5["layer"] == "canonical_repeat"
        for _ in range(15):
            r20 = evaluate_turn(st, [{"tool": "grep", "args": {"pattern": "TODO"}}])
        assert r20["exit_code"] == EXIT_STOP and r20["layer"] == "canonical_repeat"

        # 3. Layer 3: Per-operation budget (2 warning rounds, 3rd stops)
        st = default_state()
        for i in range(3):
            r = evaluate_turn(st, [{"tool": "search_mem", "args": {"query": f"q{i}"}, "result": f"res-{i}"}], default_op_budget=3)
            assert r["exit_code"] == EXIT_OK
        w1 = evaluate_turn(st, [{"tool": "search_mem", "args": {"query": "q4"}, "result": "res-4"}], default_op_budget=3)
        w2 = evaluate_turn(st, [{"tool": "search_mem", "args": {"query": "q5"}, "result": "res-5"}], default_op_budget=3)
        s3 = evaluate_turn(st, [{"tool": "search_mem", "args": {"query": "q6"}, "result": "res-6"}], default_op_budget=3)
        assert w1["exit_code"] == EXIT_STEER and w2["exit_code"] == EXIT_STEER
        assert s3["exit_code"] == EXIT_STOP and s3["layer"] == "per_op_budget"

        # 4. Layer 4: Label-stripped cyrb53 A-B-A-B stale-call detector + 0.1 decimal rounding + compaction reset
        st = default_state()
        # Initial reads of A and B are novel
        assert evaluate_turn(st, [{"tool": "bash", "args": {"command": "bench", "description": "run (1)"}, "result": "score=0.1625 items=4/100"}])["exit_code"] == EXIT_OK
        assert evaluate_turn(st, [{"tool": "read", "args": {"path": "b.py", "description": "inspect (1)"}, "result": "def b(): pass"}])["exit_code"] == EXIT_OK
        # Repeat A (with different numbered description & 0.194 -> 0.2 rounding!) and B -> A-B-A-B triggers!
        assert evaluate_turn(st, [{"tool": "bash", "args": {"command": "bench", "description": "run (2)"}, "result": "score=0.1941 items=4/100"}])["exit_code"] == EXIT_OK
        abab = evaluate_turn(st, [{"tool": "read", "args": {"path": "b.py", "description": "inspect (2)"}, "result": "def b(): pass"}])
        assert abab["exit_code"] == EXIT_STEER and abab["layer"] == "stale_call_abab", abab
        # Integer epoch change (4/100 -> 5/100) is NOT rounded away -> counts as novel!
        novel_int = evaluate_turn(st, [{"tool": "bash", "args": {"command": "bench", "description": "run (3)"}, "result": "score=0.1941 items=5/100"}])
        assert novel_int["exit_code"] == EXIT_OK, novel_int
        # Post-compaction re-read is allowed once without penalty
        mark_compacted(st)
        r_comp = evaluate_turn(st, [{"tool": "read", "args": {"path": "b.py"}, "result": "def b(): pass"}])
        assert r_comp["exit_code"] == EXIT_OK, r_comp

        # 5. Layer 5: Number-masked tool_error_streak injects [Repeated failure] at strike 3, resets uninterrupted on sibling success
        st = default_state()
        e1 = evaluate_turn(st, [{"tool": "edit", "args": {"path": "a.py"}, "is_error": True, "error": "Version conflict: expected 3097, got 3098 at line 14"}])
        e2 = evaluate_turn(st, [{"tool": "edit", "args": {"path": "a.py"}, "is_error": True, "error": "Version conflict: expected 3101, got 3105 at line 19"}])
        assert e1["exit_code"] == EXIT_OK and e2["exit_code"] == EXIT_OK
        e3 = evaluate_turn(st, [
            {"tool": "read", "args": {"path": "a.py"}, "result": "ok content"},
            {"tool": "edit", "args": {"path": "a.py"}, "is_error": True, "error": "Version conflict: expected 3200, got 3201 at line 22"},
        ])
        assert e3["exit_code"] == EXIT_STEER and e3["layer"] == "tool_error_streak"
        assert "[Repeated failure]" in e3["inject_guidance"], e3
        assert st["uninterrupted_error_turns"] == 0, "sibling success should reset uninterrupted_error_turns"

        # State persistence check (0600, O_NOFOLLOW)
        save_guard_state(sfile, st)
        assert (os.stat(sfile).st_mode & 0o777) == 0o600
        loaded = load_guard_state(sfile)
        assert loaded["same_error_streak"] == 3

        print("OK")
        return 0
    finally:
        shutil.rmtree(td, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="worker-loop-guard.py", description="5-layer deterministic worker tool-loop guard")
    p.add_argument("--selfcheck", action="store_true")
    sub = p.add_subparsers(dest="cmd")

    ev = sub.add_parser("evaluate", help="evaluate a JSON list of tool calls (from --calls-json or stdin)")
    ev.add_argument("--state-file", default="")
    ev.add_argument("--calls-json", default="", help="inline JSON array of tool call dicts (else read from stdin)")
    ev.add_argument("--burst-cap", type=int, default=50)
    ev.add_argument("--repeat-cap", type=int, default=20)
    ev.add_argument("--op-budget", type=int, default=40)
    ev.add_argument("--stale-stop-cap", type=int, default=20)
    ev.add_argument("--error-stop-cap", type=int, default=20)
    ev.add_argument("--json", action="store_true")

    mc = sub.add_parser("mark-compacted")
    mc.add_argument("--state-file", required=True)

    rs = sub.add_parser("reset")
    rs.add_argument("--state-file", required=True)
    return p


def main(argv: List[str]) -> int:
    if argv[:1] == ["selfcheck"]:
        return _selfcheck()
    args = build_parser().parse_args(argv)
    if args.selfcheck:
        return _selfcheck()
    if not args.cmd:
        build_parser().print_usage(sys.stderr)
        return EXIT_USAGE
    try:
        if args.cmd == "reset":
            save_guard_state(args.state_file, default_state())
            print("OK")
            return 0
        if args.cmd == "mark-compacted":
            st = load_guard_state(args.state_file)
            mark_compacted(st)
            save_guard_state(args.state_file, st)
            print("OK")
            return 0
        if args.cmd == "evaluate":
            raw = args.calls_json if args.calls_json else sys.stdin.read()
            calls = json.loads(raw)
            if not isinstance(calls, list):
                raise ValueError("tool calls input must be a JSON array")
            st = load_guard_state(args.state_file or None)
            out = evaluate_turn(
                st,
                calls,
                burst_cap=args.burst_cap,
                repeat_cap=args.repeat_cap,
                default_op_budget=args.op_budget,
                stale_stop_hits=args.stale_stop_cap,
                error_stop_turns=args.error_stop_cap,
            )
            if args.state_file:
                save_guard_state(args.state_file, out["state"])
            summary = {k: v for k, v in out.items() if k != "state"}
            if args.json:
                print(json.dumps(summary))
            elif summary["inject_guidance"]:
                print(summary["inject_guidance"])
            elif summary["exit_code"] != EXIT_OK:
                print(f"{summary['action'].upper()}: [{summary['layer']}] {summary['reason']}")
            return int(summary["exit_code"])
    except (OSError, ValueError) as exc:
        print(f"worker-loop-guard: {exc}", file=sys.stderr)
        return EXIT_USAGE
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
