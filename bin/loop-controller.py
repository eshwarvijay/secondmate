#!/usr/bin/env python3
"""loop-controller.py -- 4-tier semantic trajectory controller, reset-surviving negative-memory
ledger, Round-4 de-anchored convergence gate, and non-destructive forward-commit Escape Pivot.

All state is stored OUTSIDE the maker's worktree under:
  <git-common-dir>/secondmate-state/<task-id>/{trajectory.json, ledger.json}
and when SM_TEAM_MODE=1, immutable trajectory events are written to:
  audit/events/trajectory/<event_id>.json

Subcommands:
  loop-controller.py record-round --repo REPO --worktree WT --task-id ID --round N --tier TIER
                                  --base-sha SHA --verdict-file FILE [--jira-key KEY]
                                  [--grade-score FLOAT] [--error-text TXT] [--action-summary TXT]
                                  [--owner OWNER] [--batch-id BID] [--json]
  loop-controller.py ledger --repo REPO --task-id ID add-fact --key K --claim TXT --grade G --evidence REF [--round N]
  loop-controller.py ledger --repo REPO --task-id ID add-false --hypothesis TXT --refuted-by REF [--round N]
  loop-controller.py ledger --repo REPO --task-id ID add-tried --round N --summary TXT [--error-sig S] [--patch-id P]
  loop-controller.py ledger --repo REPO --task-id ID render [--max-facts 40]
  loop-controller.py diagnose-escape --repo REPO --task-id ID [--worktree WT] [--owner OWNER] [--batch-id BID]
                                     [--spec-conflict] [--budget-remaining-pct N]
                                     [--question-kind business|users|promise|irreversible|line|scope]
                                     [--directive-json JSON] [--json]
  loop-controller.py prepare-pivot --repo REPO --worktree WT --task-id ID --base-sha SHA
                                   [--root-cause-spec TXT] [--owner OWNER] [--batch-id BID] [--json]
  loop-controller.py --selfcheck | selfcheck
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ast
import datetime as dt
import hashlib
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

GRADE_RANK = {"PROVEN": 3, "TESTED": 2, "VERIFIED": 1, "DERIVED": 1, "OBSERVED": 0}
PINNED_RANK = 2
VALID_TIERS = ("light", "normal", "critical")
LATERAL_PERSONAS = ("HACKER/ENV", "ARCHITECT", "RESEARCHER", "SIMPLIFIER", "CONTRARIAN")
ALLOWED_OWNER_QUESTION_KINDS = frozenset({"business", "users", "promise", "irreversible", "line"})

# Root-file-safe location regex: matches both dir/file.ext:line AND root files like Makefile:10 or Dockerfile:8,
# while excluding URL //host:port and purely numeric 10:30 / 16:9 tokens.
_ROOT_SAFE_LOC_RE = re.compile(
    r"(?<![\w./@+:-])(?!//)(?=[\w./@+-]*[A-Za-z])"
    r"(?:[\w./@+-]*[./][\w./@+-]+|[A-Za-z][\w+-]*)"
    r":(\d+)(?:,\d+)*"
)
_URL_RE = re.compile(r"https?://\S+")
_HUNK_HDR_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@(?:\s*(.*))?$")


class LoopControllerError(Exception):
    def __init__(self, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _load_sibling(stem: str):
    path = pathlib.Path(__file__).resolve().with_name(f"{stem}.py")
    if not path.is_file():
        raise LoopControllerError(f"missing sibling module {path}", exit_code=3)
    spec = importlib.util.spec_from_file_location(f"secondmate_{stem.replace('-', '_')}", str(path))
    if spec is None or spec.loader is None:
        raise LoopControllerError(f"cannot load sibling module {path}", exit_code=3)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _trigrams(text: str) -> Set[str]:
    norm = re.sub(r"\s+", " ", (text or "").strip().lower())
    if len(norm) < 3:
        return {norm} if norm else set()
    return {norm[i : i + 3] for i in range(len(norm) - 2)}


def trigram_jaccard(a: str, b: str) -> float:
    sa, sb = _trigrams(a), _trigrams(b)
    if not sa or not sb:
        return 0.0
    return float(len(sa & sb)) / float(len(sa | sb))


def _normalize_error_sig(text: str) -> str:
    if not text:
        return ""
    s = re.sub(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b", "<ts>", text)
    s = re.sub(r"\b0x[0-9a-fA-F]+\b", "<addr>", s)
    s = re.sub(r":\d+(?::\d+)?\b", ":#", s)
    s = re.sub(r"\d+", "#", s)
    return re.sub(r"\s+", " ", s).strip()[:240]


def _compute_patch_id(gk, wt: str, rev_a: str, rev_b: str) -> str:
    """Compute git patch-id --stable via Python stdin (never a shell pipe)."""
    diff_proc = gk._git(wt, "diff", "--no-ext-diff", "--no-textconv", rev_a, rev_b, text=False)
    if not diff_proc.stdout.strip():
        return ""
    try:
        pid_proc = subprocess.run(
            ["git", "-C", wt, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "patch-id", "--stable"],
            input=diff_proc.stdout,
            capture_output=True,
            env=gk._clean_git_env(),
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise LoopControllerError(f"git patch-id failed: {exc}", exit_code=3) from exc
    if pid_proc.returncode != 0 or not pid_proc.stdout.strip():
        return ""
    return pid_proc.stdout.decode("utf-8", "replace").split()[0]


def _changed_hunk_ranges(gk, wt: str, rev_a: str, rev_b: str) -> Dict[str, List[Tuple[int, int]]]:
    diff_txt = gk._git(wt, "diff", "-U0", "--no-renames", "--no-ext-diff", "--no-textconv", rev_a, rev_b).stdout
    ranges: Dict[str, List[Tuple[int, int]]] = {}
    cur_path: Optional[str] = None
    for ln in diff_txt.splitlines():
        if ln.startswith("+++ "):
            cur_path = gk._unquote_git_header_path(ln[4:]) or None
        elif ln.startswith("@@ ") and cur_path:
            m = _HUNK_HDR_RE.match(ln)
            if m:
                start = int(m.group(1))
                cnt = int(m.group(2)) if m.group(2) is not None else 1
                end = start + max(1, cnt) - 1
                ranges.setdefault(cur_path, []).append((start, end))
    return ranges


def _enclosing_py_symbol(wt: str, rel_path: str, line_no: int) -> str:
    full = os.path.join(wt, rel_path)
    try:
        if os.path.islink(full) or not os.path.isfile(full) or os.path.getsize(full) > 512 * 1024:
            return ""
        src = pathlib.Path(full).read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=rel_path)
    except (OSError, SyntaxError):
        return ""
    best_name = ""
    best_span = 10**9
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = getattr(node, "lineno", 0)
            end = getattr(node, "end_lineno", start)
            if start <= line_no <= end and (end - start) <= best_span:
                best_name = node.name.lower()
                best_span = end - start
    return best_name


def parse_finding_record(prs, jira_key: str, text: str, wt: str) -> Dict[str, object]:
    """Parse a finding with root-file-safe location extraction (Makefile:10, Dockerfile:8, src/x.py:42)."""
    exact_id = prs.finding_id(jira_key, text)
    dclass = prs._defect_class(text)
    if "[NOLOC]" in text:
        return {
            "id": exact_id,
            "sf_fp": None,
            "text": text,
            "has_noloc": True,
            "paths": [],
            "primary_line": 0,
            "defect_class": dclass,
            "symbol": "",
            "tokens": [],
        }

    scrubbed = _URL_RE.sub(" ", text)
    locs: List[Tuple[str, int]] = []
    for m in _ROOT_SAFE_LOC_RE.finditer(scrubbed):
        full_tok = m.group(0)
        raw_p = full_tok.partition(":")[0]
        if raw_p.startswith("./"):
            raw_p = raw_p[2:]
        if not raw_p or raw_p.startswith("/") or "\\" in raw_p or "\x00" in raw_p or "@" in raw_p:
            continue
        norm_p = posixpath.normpath(raw_p)
        if norm_p in ("", ".", "..") or norm_p.startswith("../") or "/../" in f"/{norm_p}/":
            continue
        locs.append((norm_p, int(m.group(1))))

    if not locs:
        return {
            "id": exact_id,
            "sf_fp": None,
            "text": text,
            "has_noloc": True,
            "paths": [],
            "primary_line": 0,
            "defect_class": dclass,
            "symbol": "",
            "tokens": [],
        }

    paths = sorted({p for p, _ in locs})
    primary_path, primary_line = locs[0]
    sym = _enclosing_py_symbol(wt, primary_path, primary_line) if primary_path.endswith(".py") else ""
    rest = _ROOT_SAFE_LOC_RE.sub(" ", scrubbed)
    rest = prs.CTX.sub(" ", rest)
    rest = re.sub(r"\[(?:CONFIRMED|SUSPECTED|NOLOC|lens:[^\]]+)\]", " ", rest, flags=re.I)
    if not sym:
        bt = re.search(r"`([A-Za-z_][\w./:-]{2,64})`", rest)
        if bt:
            sym = bt.group(1).lower()
    toks = []
    seen = set()
    for t in re.split(r"[^a-z0-9_]+", rest.lower()):
        if len(t) >= 2 and not t.isdigit() and not re.fullmatch(r"[0-9a-f]{7,64}", t) and t not in prs._FP_STOPWORDS:
            if t not in seen:
                seen.add(t)
                toks.append(t)

    sf_fp = prs.finding_fingerprint(jira_key, text)
    if sf_fp is None and paths and len(toks) >= 2:
        anchor = sym + "|" + " ".join(toks[:8])
        payload = "\0".join(("sf:w4-root", jira_key, ",".join(paths), dclass, anchor)).encode("utf-8")
        sf_fp = "SF-" + hashlib.sha256(payload).hexdigest()[:12]

    return {
        "id": exact_id,
        "sf_fp": sf_fp,
        "text": text,
        "has_noloc": False,
        "paths": paths,
        "primary_line": primary_line,
        "defect_class": dclass,
        "symbol": sym,
        "tokens": toks[:16],
    }


def _pair_similarity(prev_f: Dict[str, object], curr_f: Dict[str, object]) -> float:
    if prev_f.get("has_noloc") or curr_f.get("has_noloc"):
        return 0.0
    if prev_f.get("id") == curr_f.get("id"):
        return 1.0
    if prev_f.get("paths") != curr_f.get("paths") or prev_f.get("defect_class") != curr_f.get("defect_class"):
        return 0.0
    if prev_f.get("sf_fp") and prev_f.get("sf_fp") == curr_f.get("sf_fp"):
        return 0.95
    ptoks = set(prev_f.get("tokens") or [])
    ctoks = set(curr_f.get("tokens") or [])
    jacc = float(len(ptoks & ctoks)) / float(len(ptoks | ctoks)) if (ptoks and ctoks) else 0.0
    same_sym = bool(prev_f.get("symbol") and prev_f.get("symbol") == curr_f.get("symbol"))
    line_close = abs(int(prev_f.get("primary_line", 0)) - int(curr_f.get("primary_line", 0))) <= 20
    if (same_sym or line_close) and jacc >= 0.45:
        return 0.5 + 0.4 * jacc
    return 0.0


def match_lineage_1to1(
    prev_findings: List[Dict[str, object]], curr_findings: List[Dict[str, object]]
) -> Tuple[Dict[int, str], List[Dict[str, object]]]:
    """Unique 1-to-1 matching from curr_findings indices -> prev_finding['id']."""
    scored: List[Tuple[float, int, int]] = []
    for ci, cf in enumerate(curr_findings):
        for pi, pf in enumerate(prev_findings):
            sim = _pair_similarity(pf, cf)
            if sim >= 0.5:
                scored.append((sim, ci, pi))
    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    used_c: Set[int] = set()
    used_p: Set[int] = set()
    matched: Dict[int, str] = {}
    for _sim, ci, pi in scored:
        if ci not in used_c and pi not in used_p:
            used_c.add(ci)
            used_p.add(pi)
            matched[ci] = str(prev_findings[pi]["id"])
    unlinked = [cf for ci, cf in enumerate(curr_findings) if ci not in matched]
    return matched, unlinked


# ---------------- Negative-Memory Ledger (reverify-inspired) ----------------

def _default_ledger() -> Dict[str, object]:
    return {"schema_version": 1, "established": [], "known_false": [], "already_tried": []}


def ledger_add_fact(
    repo: str,
    task_id: str,
    key: str,
    claim: str,
    grade: str,
    evidence: str,
    round_num: int = 1,
) -> Dict[str, object]:
    gk = _load_sibling("gate-kernel")
    grade_u = grade.strip().upper()
    if grade_u not in GRADE_RANK:
        raise LoopControllerError(f"invalid --grade {grade!r}; want one of {', '.join(GRADE_RANK)}", exit_code=2)
    if not key.strip() or not claim.strip() or not evidence.strip():
        raise LoopControllerError("--key, --claim, and tool-backed --evidence are required", exit_code=2)
    sdir = gk.state_dir_for_task(repo, task_id, create=True)
    doc = gk.read_state_json(sdir, "ledger.json", default=_default_ledger()) or _default_ledger()
    facts: List[Dict[str, object]] = list(doc.get("established") or [])

    # Anti-echo / restatement scorer: restating an existing key without raising grade scores weight 0
    for existing in facts:
        if existing.get("key") == key.strip():
            old_rank = GRADE_RANK.get(str(existing.get("grade", "OBSERVED")), 0)
            new_rank = GRADE_RANK[grade_u]
            if new_rank <= old_rank:
                return {"accepted": False, "information_gain": 0, "reason": "duplicate_or_echo_restatement"}
            existing.update({"claim": claim.strip(), "grade": grade_u, "evidence": evidence.strip(), "round": round_num})
            gk.write_state_json(sdir, "ledger.json", doc)
            return {"accepted": True, "information_gain": new_rank - old_rank, "upgraded": True}

    facts.append({
        "key": key.strip(),
        "claim": claim.strip(),
        "grade": grade_u,
        "evidence": evidence.strip(),
        "round": round_num,
        "ts": _utc_now(),
    })
    doc["established"] = facts
    gk.write_state_json(sdir, "ledger.json", doc)
    return {"accepted": True, "information_gain": GRADE_RANK[grade_u] + 1, "upgraded": False}


def ledger_add_false(repo: str, task_id: str, hypothesis: str, refuted_by: str, round_num: int = 1) -> Dict[str, object]:
    gk = _load_sibling("gate-kernel")
    if not hypothesis.strip() or not refuted_by.strip():
        raise LoopControllerError("--hypothesis and --refuted-by are required", exit_code=2)
    sdir = gk.state_dir_for_task(repo, task_id, create=True)
    doc = gk.read_state_json(sdir, "ledger.json", default=_default_ledger()) or _default_ledger()
    kf: List[Dict[str, object]] = list(doc.get("known_false") or [])
    if not any(x.get("hypothesis") == hypothesis.strip() for x in kf):
        kf.append({
            "hypothesis": hypothesis.strip(),
            "refuted_by": refuted_by.strip(),
            "round": round_num,
            "ts": _utc_now(),
        })
        doc["known_false"] = kf
        gk.write_state_json(sdir, "ledger.json", doc)
    return {"recorded": True, "known_false_count": len(kf)}


def ledger_add_tried(
    repo: str, task_id: str, round_num: int, summary: str, error_sig: str = "", patch_id: str = ""
) -> Dict[str, object]:
    gk = _load_sibling("gate-kernel")
    sdir = gk.state_dir_for_task(repo, task_id, create=True)
    doc = gk.read_state_json(sdir, "ledger.json", default=_default_ledger()) or _default_ledger()
    tried: List[Dict[str, object]] = list(doc.get("already_tried") or [])
    tried.append({
        "round": round_num,
        "summary": summary.strip(),
        "error_sig": error_sig,
        "patch_id": patch_id,
        "ts": _utc_now(),
    })
    doc["already_tried"] = tried
    gk.write_state_json(sdir, "ledger.json", doc)
    return {"recorded": True, "tried_count": len(tried)}


def render_anti_memo(repo: str, task_id: str, max_facts: int = 40) -> str:
    """Bounded context projection: PROVEN and TESTED facts are pinned and never evicted."""
    gk = _load_sibling("gate-kernel")
    sdir = gk.state_dir_for_task(repo, task_id, create=False)
    doc = gk.read_state_json(sdir, "ledger.json", default=_default_ledger()) if sdir.is_dir() else _default_ledger()
    facts = list((doc or {}).get("established") or [])
    pinned = [f for f in facts if GRADE_RANK.get(str(f.get("grade")), 0) >= PINNED_RANK]
    unpinned = [f for f in facts if GRADE_RANK.get(str(f.get("grade")), 0) < PINNED_RANK]
    budget_rem = max(0, max_facts - len(pinned))
    kept_facts = pinned + (unpinned[-budget_rem:] if budget_rem > 0 else [])

    lines = ["## ESTABLISHED FACTS (tool-verified — do NOT re-litigate)"]
    if kept_facts:
        for f in kept_facts:
            lines.append(f"- [{f['grade']}] `{f['key']}`: {f['claim']} (evidence: `{f['evidence']}`)")
    else:
        lines.append("- (none recorded yet)")

    lines.append("\n## KNOWN FALSE (already refuted — do NOT propose again)")
    kf = list((doc or {}).get("known_false") or [])
    if kf:
        for item in kf:
            lines.append(f"- REFUTED (R{item.get('round', '?')}): {item['hypothesis']} — refuted by `{item['refuted_by']}`")
    else:
        lines.append("- (none recorded yet)")

    lines.append("\n## Already tried — do NOT repeat")
    tried = list((doc or {}).get("already_tried") or [])
    if tried:
        for item in tried:
            pid = f" [patch={item['patch_id'][:12]}]" if item.get("patch_id") else ""
            lines.append(f"- Round {item.get('round', '?')}{pid}: {item.get('summary', '')}")
    else:
        lines.append("- (none recorded yet)")
    return "\n".join(lines) + "\n"


# ---------------- Progress & Team-Event Helpers ----------------

def _emit_progress_heartbeat(
    repo: str, task_id: str, owner: str, phase: str, still_achievable: str = "yes", note: str = "", batch_id: str = ""
) -> None:
    bin_dir = pathlib.Path(__file__).resolve().parent
    cmd = [
        sys.executable, "-B", str(bin_dir / "progress-ledger.py"),
        "record", "--task-id", task_id, "--owner", owner or f"sm-{task_id}",
        "--phase", phase, "--still-achievable", still_achievable,
    ]
    if note:
        cmd.extend(["--note", note[:450]])
    if batch_id:
        cmd.extend(["--batch-id", batch_id])
    subprocess.run(cmd, cwd=os.path.abspath(repo), capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})


def _maybe_write_team_trajectory_event(repo: str, record: Dict[str, object]) -> Optional[str]:
    te = _load_sibling("team-events")
    try:
        is_team = te.team_mode()
    except Exception as exc:
        raise LoopControllerError(str(exc), exit_code=2) from exc
    if not is_team:
        return None
    prev_cwd = os.getcwd()
    try:
        os.chdir(os.path.abspath(repo))
        ev_path = te.write_event("trajectory", record)
        return str(ev_path)
    except Exception as exc:
        raise LoopControllerError(f"team-mode trajectory event write failed: {exc}", exit_code=3) from exc
    finally:
        os.chdir(prev_cwd)


# ---------------- 4-Tier Round Trajectory Recording & Arbitration ----------------

def record_round(
    repo: str,
    worktree: str,
    task_id: str,
    round_num: int,
    tier: str,
    base_sha: str,
    verdict_file: str,
    jira_key: str = "TASK-1",
    grade_score: Optional[float] = None,
    error_text: str = "",
    action_summary: str = "",
    owner: str = "",
    batch_id: str = "",
) -> Dict[str, object]:
    gk = _load_sibling("gate-kernel")
    gk._validate_team_mode()
    gk.check_role("supervisor", "record-round")
    if tier not in VALID_TIERS:
        raise LoopControllerError(f"invalid --tier {tier!r}", exit_code=2)
    if round_num < 1:
        raise LoopControllerError("--round must be >= 1", exit_code=2)
    if os.path.islink(verdict_file) or not os.path.isfile(verdict_file):
        raise LoopControllerError(f"verdict file missing or symlink: {verdict_file}", exit_code=2)

    vd = _load_sibling("verdict")
    prs = _load_sibling("pr-review-state")
    raw_verdict_text = pathlib.Path(verdict_file).read_text(encoding="utf-8", errors="replace")
    verdict_word, _vcode, envelope = vd.read_verdict_with_envelope(raw_verdict_text)
    raw_findings = list((envelope or {}).get("findings") or []) if verdict_word == "fail" else []
    owner_decisions = list((envelope or {}).get("owner_decisions") or []) if isinstance(envelope, dict) else []

    base_commit = gk._git(worktree, "rev-parse", "--verify", f"{base_sha}^{{commit}}").stdout.strip()
    base_tree = gk._git(worktree, "rev-parse", "--verify", f"{base_commit}^{{tree}}").stdout.strip()
    head_sha = gk._git(worktree, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
    tree_sha = gk._git(worktree, "rev-parse", "--verify", "HEAD^{tree}").stdout.strip()
    cum_patch_id = _compute_patch_id(gk, worktree, base_commit, head_sha)

    parsed_findings = [parse_finding_record(prs, jira_key, f, worktree) for f in raw_findings]
    has_noloc_blocker = any(bool(pf["has_noloc"]) for pf in parsed_findings)
    has_security_or_test_reality = any(
        pf["defect_class"] in (prs.SECURITY_CLASSES | {"test-reality"}) for pf in parsed_findings
    )
    findings_canon_hash = hashlib.sha256(
        json.dumps(sorted(pf.get("sf_fp") or pf["id"] for pf in parsed_findings)).encode("utf-8")
    ).hexdigest()[:16]

    sdir = gk.state_dir_for_task(repo, task_id, create=True)
    traj = gk.read_state_json(sdir, "trajectory.json", default=None) or {
        "schema_version": 1,
        "task_id": task_id,
        "base_sha": base_commit,
        "base_tree_sha": base_tree,
        "tier": tier,
        "pivot_count": 0,
        "round4_used": False,
        "tried_personas": [],
        "rounds": [],
    }
    # Monotonically raise tier if escalated mid-flight
    if gk.TIER_RANK[tier] > gk.TIER_RANK.get(traj.get("tier", "normal"), 1):
        traj["tier"] = tier
    effective_tier = str(traj["tier"])

    prior_rounds: List[Dict[str, object]] = [
        r for r in (traj.get("rounds") or []) if int(r.get("round", 0)) < round_num
    ]
    prev_round = prior_rounds[-1] if prior_rounds else None

    # Tier 2 & Tier 4 lineage + hunk churn
    matched_map: Dict[int, str] = {}
    unlinked_findings: List[Dict[str, object]] = []
    reopened_findings: List[Dict[str, object]] = []
    fix_scope_churn = False
    delta_patch_id = ""
    verify_no_diff = False

    if prev_round is not None:
        prev_head = str(prev_round.get("head_sha", ""))
        prev_tree = str(prev_round.get("tree_sha", ""))
        verify_no_diff = bool(head_sha == prev_head or tree_sha == prev_tree)
        if prev_head and not verify_no_diff:
            delta_patch_id = _compute_patch_id(gk, worktree, prev_head, head_sha)
            hunks = _changed_hunk_ranges(gk, worktree, prev_head, head_sha)
        else:
            hunks = {}

        prev_f_list = list(prev_round.get("findings") or [])
        matched_map, unlinked_findings = match_lineage_1to1(prev_f_list, parsed_findings)

        # Check reopened findings from R_1..R_{r-2} absent in R_{r-1}
        older_findings: List[Dict[str, object]] = []
        for old_r in prior_rounds[:-1]:
            older_findings.extend(old_r.get("findings") or [])
        for uf in unlinked_findings:
            if any(_pair_similarity(of, uf) >= 0.5 for of in older_findings):
                reopened_findings.append(uf)
            # Fix-Scope Churn: brand-new unlinked defect landed directly inside a hunk touched by prev_head..head_sha
            for p_str in uf.get("paths") or []:
                line_no = int(uf.get("primary_line", 0))
                for h_start, h_end in hunks.get(p_str, []):
                    if (h_start - 3) <= line_no <= (h_end + 3):
                        fix_scope_churn = True

    # Tier 3: Tree SHA & Patch-ID A->B->A oscillation across base + all prior rounds
    seen_trees = {base_tree} | {str(r.get("tree_sha", "")) for r in prior_rounds[:-1] if r.get("tree_sha")}
    seen_patches = {str(r.get("patch_id", "")) for r in prior_rounds[:-1] if r.get("patch_id")}
    seen_fhashes = [str(r.get("findings_hash", "")) for r in prior_rounds]

    tree_oscillation = bool(round_num >= 2 and tree_sha in seen_trees)
    patch_id_oscillation = bool(round_num >= 2 and cum_patch_id and cum_patch_id in seen_patches)
    findings_oscillation = bool(
        len(seen_fhashes) >= 2 and findings_canon_hash == seen_fhashes[-2] and findings_canon_hash != seen_fhashes[-1]
    )

    prev_count = int(prev_round["finding_count"]) if prev_round is not None else None
    cur_count = len(parsed_findings)
    net_progress = (cur_count - prev_count) if prev_count is not None else 0
    no_net_progress = bool(round_num >= 2 and prev_count is not None and verdict_word == "fail" and net_progress >= 0)

    prev_grade = prev_round.get("grade_score") if prev_round is not None else None
    grade_regressed = bool(
        grade_score is not None and isinstance(prev_grade, (int, float)) and float(grade_score) < float(prev_grade)
    )

    err_sig = _normalize_error_sig(error_text)
    error_stagnation = False
    action_frustration = False
    if len(prior_rounds) >= 1:
        e_prev1 = str(prior_rounds[-1].get("error_sig", ""))
        if err_sig and e_prev1:
            error_stagnation = trigram_jaccard(err_sig, e_prev1) >= 0.85
        a_prev1 = str(prior_rounds[-1].get("action_summary", ""))
        if action_summary and a_prev1:
            action_frustration = trigram_jaccard(action_summary, a_prev1) >= 0.85

    # Arbitrate deterministic loop decision
    tripwires: List[str] = []
    if tree_oscillation:
        tripwires.append("tree_sha_oscillation")
    if patch_id_oscillation:
        tripwires.append("patch_id_oscillation")
    if findings_oscillation:
        tripwires.append("findings_hash_oscillation")
    if verify_no_diff:
        tripwires.append("verify_no_diff")
    if fix_scope_churn:
        tripwires.append("fix_scope_churn")
    if no_net_progress:
        tripwires.append("no_net_progress")
    if grade_regressed:
        tripwires.append("grade_regressed")
    if error_stagnation:
        tripwires.append("error_trigram_stagnation")
    if action_frustration:
        tripwires.append("action_trigram_frustration")

    maker_dispatch: Dict[str, object] = {"fresh_session": False, "capability_bump": "same_tier", "de_anchor": False}
    decision = "CONTINUE_FIX_ROUND"
    reason = "proceed to next fix round"

    if verdict_word == "pass":
        if owner_decisions and batch_id:
            decision = "HOLD_FOR_OWNER_DECISION"
            reason = "verdict passed with spec-silent owner_decisions in batch mode"
        else:
            decision = "PASS_TO_GATE"
            reason = "checker passed; proceed to env-scrubbed verify-gate.sh"
    elif verdict_word != "fail":
        decision = "CHECKER_ERROR_OR_REFUSED"
        reason = f"checker returned non-pass/non-fail verdict '{verdict_word}'"
    else:
        # verdict == fail
        if int(traj.get("pivot_count", 0)) >= 1:
            # Attempt 2 post-pivot budget: max 2 rounds (round 1 may get 1 fix round iff zero tripwires; round >=2 stops)
            if round_num >= 2 or bool(tripwires):
                decision = "HARD_STOP"
                reason = "SM_STUCK_NEED_HUMAN:post-pivot-failed"
        elif round_num >= 4:
            decision = "HARD_STOP"
            reason = "SM_STUCK_NEED_HUMAN:round4-cleanup-failed"
        elif round_num == 2 and bool(tripwires):
            decision = "TRIGGER_ESCAPE_DIAGNOSTIC"
            reason = f"early Round-2 tripwire fired: {', '.join(tripwires)}"
        elif round_num == 3:
            # Strict Round-3 convergence check for 1-shot Round-4 cleanup
            counts = [int(r.get("finding_count", 0)) for r in prior_rounds[-2:]] + [cur_count]
            strict_monotonic = len(counts) == 3 and counts[0] > counts[1] > counts[2] and (1 <= counts[2] <= 2)
            full_1to1_lineage = len(unlinked_findings) == 0 and len(reopened_findings) == 0 and len(matched_map) == cur_count
            no_tripwires = len(tripwires) == 0
            if (
                effective_tier != "critical"
                and not traj.get("round4_used")
                and int(traj.get("pivot_count", 0)) == 0
                and strict_monotonic
                and not has_noloc_blocker
                and full_1to1_lineage
                and no_tripwires
                and not has_security_or_test_reality
            ):
                traj["round4_used"] = True
                decision = "PERMIT_ROUND_4_CLEANUP"
                reason = f"strict convergence {counts[0]}->{counts[1]}->{counts[2]} with 100% 1:1 lineage; 1 final de-anchored +1-tier round permitted"
                maker_dispatch = {"fresh_session": True, "capability_bump": "+1_tier", "de_anchor": True}
            else:
                decision = "TRIGGER_ESCAPE_DIAGNOSTIC"
                why_blocked = []
                if effective_tier == "critical":
                    why_blocked.append("tier==critical")
                if not strict_monotonic:
                    why_blocked.append(f"non_converging_counts={counts}")
                if has_noloc_blocker:
                    why_blocked.append("has_noloc_blocker")
                if not full_1to1_lineage:
                    why_blocked.append(f"unlinked={len(unlinked_findings)},reopened={len(reopened_findings)}")
                if not no_tripwires:
                    why_blocked.append(f"tripwires={tripwires}")
                if has_security_or_test_reality:
                    why_blocked.append("security_or_test_reality_defect")
                reason = "3-Strike Architectural Rule triggered (" + "; ".join(why_blocked) + ")"

    round_entry = {
        "round": round_num,
        "verdict": verdict_word,
        "head_sha": head_sha,
        "tree_sha": tree_sha,
        "patch_id": cum_patch_id,
        "delta_patch_id": delta_patch_id,
        "finding_count": cur_count,
        "findings": parsed_findings,
        "findings_hash": findings_canon_hash,
        "lineage_matched_count": len(matched_map),
        "unlinked_count": len(unlinked_findings),
        "reopened_count": len(reopened_findings),
        "has_noloc_blocker": has_noloc_blocker,
        "has_security_or_test_reality": has_security_or_test_reality,
        "owner_decisions": owner_decisions,
        "net_progress": net_progress,
        "grade_score": grade_score,
        "error_sig": err_sig,
        "action_summary": action_summary,
        "tripwires": tripwires,
        "decision": decision,
        "ts": _utc_now(),
    }
    traj["rounds"] = prior_rounds + [round_entry]
    gk.write_state_json(sdir, "trajectory.json", traj)

    if verdict_word == "fail":
        summary_txt = action_summary or f"{cur_count} finding(s): " + "; ".join(f["text"][:80] for f in parsed_findings[:2])
        ledger_add_tried(repo, task_id, round_num, summary_txt, error_sig=err_sig, patch_id=cum_patch_id)

    if decision == "TRIGGER_ESCAPE_DIAGNOSTIC" and owner:
        _emit_progress_heartbeat(repo, task_id, owner, "escape_diagnostic", "yes", "running-escape-diagnostic", batch_id)

    event_path = _maybe_write_team_trajectory_event(
        repo,
        {
            "task_id": task_id,
            "ev": "round_recorded",
            "round": round_num,
            "tier": effective_tier,
            "verdict": verdict_word,
            "finding_count": cur_count,
            "decision": decision,
            "pivot_count": int(traj.get("pivot_count", 0)),
            "round4_used": bool(traj.get("round4_used")),
            "head_sha": head_sha,
            "ts": _utc_now(),
        },
    )

    return {
        "task_id": task_id,
        "round": round_num,
        "tier": effective_tier,
        "verdict": verdict_word,
        "decision": decision,
        "reason": reason,
        "finding_count": cur_count,
        "lineage_matched_count": len(matched_map),
        "unlinked_count": len(unlinked_findings),
        "reopened_count": len(reopened_findings),
        "has_noloc_blocker": has_noloc_blocker,
        "tripwires": tripwires,
        "maker_dispatch": maker_dispatch,
        "scoped_rereview_recommended": bool(verdict_word == "fail" and decision in ("CONTINUE_FIX_ROUND", "PERMIT_ROUND_4_CLEANUP")),
        "fix_base_sha": head_sha,
        "team_event_path": event_path or "",
    }


# ---------------- Escape Diagnostic, Non-Relaxing AC Contract & Lateral Routing ----------------

def validate_conductor_directive(directive: Optional[Dict[str, object]]) -> Tuple[bool, str]:
    """Ouroboros-style non-relaxing directive contract: Supervisor may NEVER weaken user goal/AC/constraints."""
    if not directive:
        return True, "ok"
    for field in ("preserve_goal", "preserve_acceptance_criteria", "preserve_constraints", "preserve_non_goals"):
        if directive.get(field, True) is not True:
            return False, f"NON_RELAXING_AC_VIOLATION: autonomous pivot cannot set {field}=False (requires human approval)"
    return True, "ok"


def _select_lateral_persona(rounds: List[Dict[str, object]], tried: List[str]) -> Optional[str]:
    all_trips = {t for r in rounds for t in (r.get("tripwires") or [])}
    preferred: List[str] = []
    if "error_trigram_stagnation" in all_trips:
        preferred.append("HACKER/ENV")
    if {"tree_sha_oscillation", "patch_id_oscillation", "findings_hash_oscillation", "fix_scope_churn"} & all_trips:
        preferred.append("ARCHITECT")
    if "verify_no_diff" in all_trips:
        preferred.append("RESEARCHER")
    preferred.extend(["SIMPLIFIER", "ARCHITECT", "HACKER/ENV", "RESEARCHER", "CONTRARIAN"])
    for p in preferred:
        if p in LATERAL_PERSONAS and p not in tried:
            return p
    return None


def _has_non_maker_human_commits(gk, wt: str, base_sha: str, maker_pattern: str) -> bool:
    rx = re.compile(maker_pattern, re.I)
    proc = gk._git(wt, "log", "--format=%an <%ae>", f"{base_sha}..HEAD", check=False)
    if proc.returncode != 0:
        return True
    for line in proc.stdout.splitlines():
        if line.strip() and not rx.search(line.strip()):
            return True
    return False


def diagnose_escape(
    repo: str,
    task_id: str,
    worktree: Optional[str] = None,
    owner: str = "",
    batch_id: str = "",
    spec_conflict: bool = False,
    budget_remaining_pct: float = 100.0,
    question_kind: str = "",
    directive: Optional[Dict[str, object]] = None,
    has_human_commits: bool = False,
    maker_author_pattern: str = "",
) -> Dict[str, object]:
    gk = _load_sibling("gate-kernel")
    gk._validate_team_mode()
    gk.check_role("supervisor", "diagnose-escape")
    prs = _load_sibling("pr-review-state")

    # Andon owner-escalation filter: reject lazy 'scope' questions from paging human owner
    if question_kind == "scope":
        raise LoopControllerError(
            "ANDON_FILTER_REJECTED: question_kind='scope' belongs to the Supervisor; only business|users|promise|irreversible|line may page human owner",
            exit_code=2,
        )
    if question_kind and question_kind not in ALLOWED_OWNER_QUESTION_KINDS:
        raise LoopControllerError(f"invalid --question-kind {question_kind!r}", exit_code=2)

    sdir = gk.state_dir_for_task(repo, task_id, create=True)
    traj = gk.read_state_json(sdir, "trajectory.json", default=None) or {
        "schema_version": 1,
        "task_id": task_id,
        "tier": "normal",
        "pivot_count": 0,
        "round4_used": False,
        "tried_personas": [],
        "rounds": [],
    }

    _emit_progress_heartbeat(repo, task_id, owner or f"sm-{task_id}", "escape_diagnostic", "yes", "escape-diagnostic", batch_id)

    rounds: List[Dict[str, object]] = list(traj.get("rounds") or [])
    tried_personas: List[str] = list(traj.get("tried_personas") or [])
    persona = _select_lateral_persona(rounds, tried_personas)

    dir_ok, dir_reason = validate_conductor_directive(directive)
    e3a_blockers: List[str] = []
    if not dir_ok:
        e3a_blockers.append(dir_reason)
    if spec_conflict:
        e3a_blockers.append("spec_conflict")
    if str(traj.get("tier")) == "critical":
        e3a_blockers.append("tier_critical")
    if int(traj.get("pivot_count", 0)) >= 1:
        e3a_blockers.append("pivot_cap_exhausted")
    if budget_remaining_pct < 30.0:
        e3a_blockers.append(f"low_budget_headroom:{budget_remaining_pct:.1f}%")
    if persona is None:
        e3a_blockers.append("lateral_personas_exhausted")

    for r in rounds:
        if r.get("owner_decisions"):
            e3a_blockers.append("unresolved_owner_decisions")
        for f in r.get("findings") or []:
            dc = str(f.get("defect_class", ""))
            if dc in (prs.SECURITY_CLASSES | {"test-reality"}):
                e3a_blockers.append(f"forbidden_autonomous_pivot_class:{dc}")

    wt = worktree or gk._discover_worktree_for_task(repo, task_id)
    base_sha = str(traj.get("base_sha", ""))
    if has_human_commits:
        e3a_blockers.append("human_commits_present")
    elif wt and base_sha and maker_author_pattern:
        if _has_non_maker_human_commits(gk, wt, base_sha, maker_author_pattern):
            e3a_blockers.append("human_commits_present")

    # Check active remote queued PR ref `refs/remotes/origin/sm-pr/<task_id>`
    qref = gk._git(repo, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/sm-pr/{task_id}", check=False)
    if qref.returncode == 0:
        e3a_blockers.append("active_remote_queued_pr")

    dedup_blockers = list(dict.fromkeys(e3a_blockers))
    if dedup_blockers:
        path = "PATH_E3A_ANDON"
        next_step = "escalate immediately to human via hold.py (non-relaxing AC; present Option A vs Option B)"
    else:
        path = "PATH_E3B_CLEAN_PIVOT"
        tried_personas.append(persona)
        traj["tried_personas"] = tried_personas
        gk.write_state_json(sdir, "trajectory.json", traj)
        next_step = "run prepare-pivot to quarantine .secondmate/* and commit forward clean-slate tree"

    return {
        "task_id": task_id,
        "escape_path": path,
        "lateral_persona": persona or "EXHAUSTED",
        "e3a_reasons": dedup_blockers,
        "anti_memo": render_anti_memo(repo, task_id),
        "next_step": next_step,
    }


# ---------------- Path E3b: Quarantine + Forward Clean-Slate Commit ----------------

def _safe_quarantine_file(src: pathlib.Path, dst_dir: pathlib.Path) -> bool:
    try:
        lst = os.lstat(str(src))
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise LoopControllerError(f"refusing symlink or non-regular file in .secondmate/: {src}", exit_code=3)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(src), flags)
    try:
        data = os.read(fd, 1024 * 1024)
    finally:
        os.close(fd)
    dst_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(str(dst_dir), 0o700)
    dst = dst_dir / src.name
    wfd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(wfd, data)
    finally:
        os.close(wfd)
    os.unlink(str(src))
    return True


def _merge_deferred_observations(gk, repo: str, wt: str, task_id: str) -> bool:
    src = pathlib.Path(wt) / ".secondmate" / "deferred.md"
    try:
        lst = os.lstat(str(src))
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise LoopControllerError(f"refusing symlink or non-regular deferred.md: {src}", exit_code=3)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(src), flags)
    try:
        raw = os.read(fd, 65536).decode("utf-8", errors="replace")
    finally:
        os.close(fd)
    if not raw.strip():
        return False

    cdir = gk.resolve_common_dir(repo)
    ddir = cdir / "secondmate-deferred"
    gk._ensure_secure_dir(ddir)
    dst = ddir / f"{task_id}.md"
    existing = ""
    if os.path.lexists(str(dst)):
        dlst = os.lstat(str(dst))
        if stat.S_ISLNK(dlst.st_mode) or not stat.S_ISREG(dlst.st_mode):
            raise LoopControllerError(f"refusing symlink deferred target: {dst}", exit_code=3)
        existing = dst.read_text(encoding="utf-8", errors="replace")

    existing_lines = {ln.strip() for ln in existing.splitlines() if ln.strip()}
    merged_lines = [ln for ln in existing.splitlines()]
    for ln in raw.splitlines():
        if ln.strip() and ln.strip() not in existing_lines:
            merged_lines.append(ln)
            existing_lines.add(ln.strip())
    merged_text = "\n".join(merged_lines).rstrip() + "\n"

    # Write both to staging (<common-dir>/secondmate-deferred/<id>.md) AND keep merged copy in <wt>/.secondmate/deferred.md
    # so close-out.sh's O_TRUNC harvest preserves Attempt 1 + Attempt 2 observations!
    for target_p in (dst, src):
        tmp = target_p.parent / f".tmp-def-{os.getpid()}-{target_p.name}"
        wfd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.write(wfd, merged_text.encode("utf-8"))
        finally:
            os.close(wfd)
        os.replace(str(tmp), str(target_p))
    return True


def prepare_pivot(
    repo: str,
    worktree: str,
    task_id: str,
    base_sha: str,
    root_cause_spec: str = "",
    owner: str = "",
    batch_id: str = "",
    maker_author_pattern: str = "",
) -> Dict[str, object]:
    """Execute Path E3b 1-shot clean-slate forward pivot without git reset --hard or touching $FUNES_HOME/spool."""
    gk = _load_sibling("gate-kernel")
    gk._validate_team_mode()
    gk.check_role("supervisor", "prepare-pivot")
    prs = _load_sibling("pr-review-state")

    sdir = gk.state_dir_for_task(repo, task_id, create=True)
    traj = gk.read_state_json(sdir, "trajectory.json", default=None) or {
        "schema_version": 1,
        "task_id": task_id,
        "tier": "normal",
        "pivot_count": 0,
        "round4_used": False,
        "tried_personas": [],
        "rounds": [],
    }

    # Hard fail-closed re-checks before touching git
    if int(traj.get("pivot_count", 0)) >= 1:
        raise LoopControllerError("REFUSE: Path E3b pivot already used (max 1 autonomous pivot per task)", exit_code=2)
    if str(traj.get("tier")) == "critical":
        raise LoopControllerError("REFUSE: autonomous Path E3b pivot is forbidden on tier=critical (use Path E3a hold.py)", exit_code=2)
    for r in traj.get("rounds") or []:
        for f in r.get("findings") or []:
            dc = str(f.get("defect_class", ""))
            if dc in (prs.SECURITY_CLASSES | {"test-reality"}):
                raise LoopControllerError(
                    f"REFUSE: autonomous Path E3b pivot forbidden when round history contains {dc} defect",
                    exit_code=2,
                )

    base_commit = gk._git(worktree, "rev-parse", "--verify", f"{base_sha}^{{commit}}").stdout.strip()
    base_tree = gk._git(worktree, "rev-parse", "--verify", f"{base_commit}^{{tree}}").stdout.strip()
    attempt1_head = gk._git(worktree, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()

    if maker_author_pattern and _has_non_maker_human_commits(gk, worktree, base_commit, maker_author_pattern):
        raise LoopControllerError("REFUSE: non-maker human commits present in branch; escalate via Path E3a", exit_code=2)

    # Ensure /.secondmate/ is excluded locally in git info/exclude (even if worktree wasn't marked by mark-maker.sh)
    excl_proc = gk._git(worktree, "rev-parse", "--git-path", "info/exclude", check=False)
    if excl_proc.returncode == 0 and excl_proc.stdout.strip():
        excl_p = excl_proc.stdout.strip()
        if not os.path.isabs(excl_p):
            excl_p = os.path.join(worktree, excl_p)
        if not os.path.islink(excl_p):
            os.makedirs(os.path.dirname(excl_p), exist_ok=True)
            cur_excl = pathlib.Path(excl_p).read_text(encoding="utf-8", errors="replace") if os.path.isfile(excl_p) else ""
            if "/.secondmate/" not in cur_excl.splitlines():
                with open(excl_p, "a", encoding="utf-8") as ef:
                    if cur_excl and not cur_excl.endswith("\n"):
                        ef.write("\n")
                    ef.write("/.secondmate/\n")

    # Ensure worktree has no dirty uncommitted edits outside /.secondmate/ before pivoting
    st = gk._git(worktree, "status", "-z", "--porcelain=v1", "--untracked-files=all", text=False)
    dirty_recs = [
        rec for rec in st.stdout.split(b"\x00")
        if rec and not (rec.startswith(b"?? .secondmate/") or rec == b"?? .secondmate")
    ]
    if dirty_recs:
        raise LoopControllerError("REFUSE: worktree has uncommitted/untracked changes; commit or inspect before pivot", exit_code=2)

    # 1. Quarantine <wt>/.secondmate/{round-state.md,feature-list.json,last-verdict.md} & merge deferred.md
    wt_sm = pathlib.Path(worktree) / ".secondmate"
    attempt1_dir = sdir / "attempt-1"
    wt_attempt1_dir = wt_sm / "attempt-1"
    quarantined: List[str] = []
    if os.path.lexists(str(wt_sm)):
        smlst = os.lstat(str(wt_sm))
        if stat.S_ISLNK(smlst.st_mode):
            raise LoopControllerError(f"refusing symlinked .secondmate directory: {wt_sm}", exit_code=3)
        for fname in ("round-state.md", "feature-list.json", "last-verdict.md"):
            if _safe_quarantine_file(wt_sm / fname, attempt1_dir):
                wt_attempt1_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(str(wt_attempt1_dir), 0o700)
                qdata = (attempt1_dir / fname).read_bytes()
                qfd = os.open(str(wt_attempt1_dir / fname), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
                try:
                    os.write(qfd, qdata)
                finally:
                    os.close(qfd)
                quarantined.append(fname)
        _merge_deferred_observations(gk, repo, worktree, task_id)

    # 2. Forward clean-slate tree restoration on sm/<task-id> (ZERO git reset --hard; safe for Draft PRs!)
    added_since_base_raw = gk._git(
        worktree, "diff", "--no-renames", "--diff-filter=A", "--name-only", "-z", base_commit, attempt1_head, text=False
    ).stdout
    added_paths = [p.decode("utf-8", "strict") for p in added_since_base_raw.split(b"\x00") if p]

    # Unlink Attempt-1 added files/dirs BEFORE checkout-index so file->dir replacements in Attempt 1 never collide
    wt_real = os.path.realpath(worktree)
    for rel_p in added_paths:
        cand = os.path.join(wt_real, rel_p)
        if os.path.lexists(cand):
            parent_real = os.path.realpath(os.path.dirname(cand))
            if parent_real == wt_real or parent_real.startswith(wt_real + os.sep):
                if os.path.islink(cand) or not os.path.isdir(cand):
                    os.unlink(cand)
    gk._git(worktree, "clean", "-ffd")

    gk._git(worktree, "read-tree", "--empty")
    gk._git(worktree, "read-tree", base_commit)
    gk._git(worktree, "checkout-index", "-f", "-a")
    gk._git(worktree, "clean", "-ffd")

    written_tree = gk._git(worktree, "write-tree").stdout.strip()
    if written_tree != base_tree:
        raise LoopControllerError(
            f"clean-slate tree mismatch: expected {base_tree}, got {written_tree}",
            exit_code=3,
        )

    cur_tree = gk._git(worktree, "rev-parse", "HEAD^{tree}").stdout.strip()
    if cur_tree != base_tree:
        cfg_name = gk._git(worktree, "config", "--get", "user.name", check=False).stdout.strip()
        cfg_email = gk._git(worktree, "config", "--get", "user.email", check=False).stdout.strip()
        commit_cfg: List[str] = []
        if not cfg_name:
            commit_cfg.extend(["-c", "user.name=secondmate-supervisor"])
        if not cfg_email:
            commit_cfg.extend(["-c", "user.email=secondmate@example.invalid"])
        gk._git(
            worktree,
            *commit_cfg,
            "commit",
            "-q",
            "-m",
            f"chore(secondmate): clean-slate forward pivot to base {base_commit[:12]} (attempt 2)",
        )
    new_head = gk._git(worktree, "rev-parse", "HEAD^{commit}").stdout.strip()

    # Verify fast-forward ancestry from Attempt 1 HEAD -> Attempt 2 clean-slate HEAD
    anc = gk._git(worktree, "merge-base", "--is-ancestor", attempt1_head, new_head, check=False)
    if anc.returncode != 0:
        raise LoopControllerError("forward clean-slate commit failed ancestry invariant", exit_code=3)

    # 3. Persist pivot_count = 1, archive Attempt-1 rounds, and reset rounds for Attempt 2 AFTER git succeeded
    _emit_progress_heartbeat(repo, task_id, owner or f"sm-{task_id}", "pivot_started", "yes", "attempt-2-clean-slate", batch_id)
    traj["pivot_count"] = 1
    traj["attempt1_head_sha"] = attempt1_head
    traj["attempt1_rounds"] = list(traj.get("rounds") or [])
    traj["rounds"] = []
    traj["pivoted_at"] = _utc_now()
    gk.write_state_json(sdir, "trajectory.json", traj)

    # 4. Write Attempt-2 Root-Cause Brief + Anti-Memo outside worktree
    persona = (traj.get("tried_personas") or ["ARCHITECT"])[-1]
    anti_memo = render_anti_memo(repo, task_id)
    brief_text = (
        f"# Attempt 2 — Clean-Slate Root-Cause Spec (`{task_id}`)\n\n"
        f"- **Prior Attempt Quarantined:** `{attempt1_head[:12]}` -> Forward Clean-Slate HEAD `{new_head[:12]}` (tree == base `{base_commit[:12]}`)\n"
        f"- **Lateral Reframing Lens:** `{persona}`\n"
        "- **Maker Dispatch Requirement:** Spawn a FRESH `+1`-capability-tier Maker session (de-anchored from Attempt 1).\n\n"
        "## Root-Cause Specification\n"
        f"{root_cause_spec.strip() or '(Supervisor: supply concrete root-cause spec here before dispatching Attempt-2 Maker.)'}\n\n"
        f"{anti_memo}"
    )
    brief_path = sdir / "attempt-2-brief.md"
    wfd = os.open(str(brief_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(wfd, brief_text.encode("utf-8"))
    finally:
        os.close(wfd)

    _maybe_write_team_trajectory_event(
        repo,
        {
            "task_id": task_id,
            "ev": "pivot_prepared",
            "attempt1_head_sha": attempt1_head,
            "clean_slate_head_sha": new_head,
            "base_sha": base_commit,
            "pivot_count": 1,
            "quarantined_files": quarantined,
            "ts": _utc_now(),
        },
    )

    return {
        "task_id": task_id,
        "pivot_count": 1,
        "attempt1_head_sha": attempt1_head,
        "clean_slate_head_sha": new_head,
        "base_sha": base_commit,
        "tree_matches_base": True,
        "is_fast_forward": True,
        "quarantined_files": quarantined,
        "attempt2_brief_path": str(brief_path),
        "maker_dispatch": {"fresh_session": True, "capability_bump": "+1_tier", "de_anchor": True},
    }


def _selfcheck() -> int:
    saved_env = {k: os.environ.get(k) for k in ("SM_TEAM_MODE", "SM_AGENT_ROLE", "SM_KERNEL_STATE_ROOT")}
    os.environ["SM_TEAM_MODE"] = "0"
    os.environ["SM_AGENT_ROLE"] = "supervisor"
    os.environ.pop("SM_KERNEL_STATE_ROOT", None)
    td = tempfile.mkdtemp(prefix="loop-ctrl-sc-")
    try:
        gk = _load_sibling("gate-kernel")
        repo = os.path.join(td, "repo")
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        gk._git(repo, "config", "user.email", "maker@example.com")
        gk._git(repo, "config", "user.name", "maker")
        with open(os.path.join(repo, "Makefile"), "w", encoding="utf-8") as f:
            f.write("all:\n\techo base\n")
        os.makedirs(os.path.join(repo, "src"), exist_ok=True)
        with open(os.path.join(repo, "src", "calc.py"), "w", encoding="utf-8") as f:
            f.write("def add(a, b):\n    return a + b\n")
        gk._git(repo, "add", "--", "Makefile", "src/calc.py")
        gk._git(repo, "commit", "-q", "-m", "base")
        base_sha = gk._git(repo, "rev-parse", "HEAD").stdout.strip()

        def write_verdict(name: str, verdict: str, findings: List[str]) -> str:
            vp = os.path.join(td, name)
            env = {"verdict": verdict, "findings": findings, "diagnostic": "", "lens_coverage": {"qa/coverage": True}}
            with open(vp, "w", encoding="utf-8") as vf:
                vf.write("prose\n```json\n" + json.dumps(env) + "\n```\n")
            return vp

        # Case A: Strict convergence 3 -> 2 -> 1 (including root-file Makefile:10 -> Makefile:12!) grants PERMIT_ROUND_4_CLEANUP
        wt1 = os.path.join(td, "wt-conv")
        gk._git(repo, "worktree", "add", "-q", "-b", "sm/t-conv", wt1, "main")
        with open(os.path.join(wt1, "Makefile"), "w", encoding="utf-8") as f:
            f.write("all:\n\techo r1\n")
        gk._git(wt1, "commit", "-qam", "r1")
        v1 = write_verdict("v1.md", "fail", [
            "Makefile:2 target build missing phony declaration [CONFIRMED]",
            "src/calc.py:2 add crashes on None input [CONFIRMED]",
            "src/calc.py:2 add overflows on negative bound [CONFIRMED]",
        ])
        r1 = record_round(repo, wt1, "t-conv", 1, "normal", base_sha, v1)
        assert r1["decision"] == "CONTINUE_FIX_ROUND", r1

        with open(os.path.join(wt1, "Makefile"), "w", encoding="utf-8") as f:
            f.write("# header\n\nall:\n\techo r2\n")
        gk._git(wt1, "commit", "-qam", "r2")
        v2 = write_verdict("v2.md", "fail", [
            "Makefile:4 target build missing phony declaration [CONFIRMED]",
            "src/calc.py:2 add crashes on None input [CONFIRMED]",
        ])
        r2 = record_round(repo, wt1, "t-conv", 2, "normal", base_sha, v2)
        assert r2["decision"] == "CONTINUE_FIX_ROUND" and r2["lineage_matched_count"] == 2, r2

        with open(os.path.join(wt1, "src", "calc.py"), "w", encoding="utf-8") as f:
            f.write("def add(a, b):\n    return (a or 0) + (b or 0)\n")
        gk._git(wt1, "commit", "-qam", "r3")
        v3 = write_verdict("v3.md", "fail", [
            "Makefile:4 target build missing phony declaration [CONFIRMED]",
        ])
        r3 = record_round(repo, wt1, "t-conv", 3, "normal", base_sha, v3)
        assert r3["decision"] == "PERMIT_ROUND_4_CLEANUP" and r3["maker_dispatch"]["capability_bump"] == "+1_tier", r3

        # Case B: Unlinked root-file regression in R3 (Makefile:2 new bug not in R2) blocks R4 -> TRIGGER_ESCAPE_DIAGNOSTIC
        wt2 = os.path.join(td, "wt-pivot")
        gk._git(repo, "worktree", "add", "-q", "-b", "sm/t-pivot", wt2, "main")
        os.makedirs(os.path.join(wt2, ".secondmate"), exist_ok=True)
        for fn, body in (
            ("round-state.md", "anchored bad plan\n"),
            ("last-verdict.md", "old verdict\n"),
            ("deferred.md", "- src/calc.py:1 — pre-existing note from attempt 1\n"),
        ):
            with open(os.path.join(wt2, ".secondmate", fn), "w", encoding="utf-8") as f:
                f.write(body)
        # Ensure local exclude ignores /.secondmate/ like mark-maker.sh
        excl = os.path.join(repo, ".git", "info", "exclude")
        os.makedirs(os.path.dirname(excl), exist_ok=True)
        with open(excl, "a", encoding="utf-8") as ef:
            ef.write("\n/.secondmate/\n")

        # Test A -> B -> A oscillation at Round 2!
        with open(os.path.join(wt2, "src", "added_in_a1.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        gk._git(wt2, "add", "--", "src/added_in_a1.py")
        gk._git(wt2, "commit", "-qm", "commit A")
        record_round(repo, wt2, "t-pivot", 1, "normal", base_sha, v2)

        # Revert back to base tree on commit B -> tree_sha matches base_tree -> immediate Round-2 tripwire!
        os.unlink(os.path.join(wt2, "src", "added_in_a1.py"))
        gk._git(wt2, "add", "-u")
        gk._git(wt2, "commit", "-qm", "revert to base")
        r_osc = record_round(repo, wt2, "t-pivot", 2, "normal", base_sha, v2)
        assert r_osc["decision"] == "TRIGGER_ESCAPE_DIAGNOSTIC" and "tree_sha_oscillation" in r_osc["tripwires"], r_osc

        # Add dirty Attempt-1 commit again so prepare-pivot proves forward clean-slate restoration
        with open(os.path.join(wt2, "src", "added_in_a1.py"), "w", encoding="utf-8") as f:
            f.write("x = 2\n")
        gk._git(wt2, "add", "--", "src/added_in_a1.py")
        gk._git(wt2, "commit", "-qm", "attempt 1 broken file")
        a1_head = gk._git(wt2, "rev-parse", "HEAD").stdout.strip()

        # Negative-memory ledger: pinned PROVEN + anti-echo + KNOWN FALSE
        g1 = ledger_add_fact(repo, "t-pivot", "db.tx", "SQLite autocommit is off", "PROVEN", "src/db.py:12", 1)
        g2 = ledger_add_fact(repo, "t-pivot", "db.tx", "SQLite autocommit is off", "OBSERVED", "echo", 2)
        assert g1["accepted"] is True and g2["accepted"] is False and g2["information_gain"] == 0
        ledger_add_false(repo, "t-pivot", "Global lock fixes ordering", "pytest -k test_order failed", 2)
        memo = render_anti_memo(repo, "t-pivot")
        assert "ESTABLISHED FACTS" in memo and "KNOWN FALSE" in memo and "Already tried" in memo

        # Non-relaxing AC check blocks weakenings
        diag_relax = diagnose_escape(
            repo, "t-pivot", worktree=wt2, directive={"preserve_acceptance_criteria": False}
        )
        assert diag_relax["escape_path"] == "PATH_E3A_ANDON", diag_relax

        # Clean code-only escape authorizes PATH_E3B_CLEAN_PIVOT -> prepare_pivot
        diag_ok = diagnose_escape(repo, "t-pivot", worktree=wt2)
        assert diag_ok["escape_path"] == "PATH_E3B_CLEAN_PIVOT", diag_ok

        piv = prepare_pivot(repo, wt2, "t-pivot", base_sha, root_cause_spec="Fix boundary in calc.py")
        assert piv["tree_matches_base"] is True and piv["is_fast_forward"] is True, piv
        assert not os.path.exists(os.path.join(wt2, "src", "added_in_a1.py"))
        assert not os.path.exists(os.path.join(wt2, ".secondmate", "round-state.md"))
        assert os.path.isfile(os.path.join(wt2, ".secondmate", "deferred.md"))
        assert os.path.isfile(piv["attempt2_brief_path"])
        # Second pivot attempt is refused (max 1 per task)
        try:
            prepare_pivot(repo, wt2, "t-pivot", base_sha)
            raise AssertionError("second pivot should have been refused")
        except LoopControllerError as exc:
            assert exc.exit_code == 2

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
    p = argparse.ArgumentParser(prog="loop-controller.py", description="4-tier semantic trajectory & escape pivot controller")
    p.add_argument("--selfcheck", action="store_true")
    sub = p.add_subparsers(dest="cmd")

    rr = sub.add_parser("record-round")
    rr.add_argument("--repo", required=True)
    rr.add_argument("--worktree", required=True)
    rr.add_argument("--task-id", required=True)
    rr.add_argument("--round", type=int, required=True)
    rr.add_argument("--tier", default="normal", choices=VALID_TIERS)
    rr.add_argument("--base-sha", required=True)
    rr.add_argument("--verdict-file", required=True)
    rr.add_argument("--jira-key", default="TASK-1")
    rr.add_argument("--grade-score", type=float, default=None)
    rr.add_argument("--error-text", default="")
    rr.add_argument("--action-summary", default="")
    rr.add_argument("--owner", default="")
    rr.add_argument("--batch-id", default="")
    rr.add_argument("--json", action="store_true")

    lg = sub.add_parser("ledger")
    lg.add_argument("--repo", required=True)
    lg.add_argument("--task-id", required=True)
    lsub = lg.add_subparsers(dest="lcmd", required=True)
    af = lsub.add_parser("add-fact")
    af.add_argument("--key", required=True)
    af.add_argument("--claim", required=True)
    af.add_argument("--grade", required=True)
    af.add_argument("--evidence", required=True)
    af.add_argument("--round", type=int, default=1)
    ak = lsub.add_parser("add-false")
    ak.add_argument("--hypothesis", required=True)
    ak.add_argument("--refuted-by", required=True)
    ak.add_argument("--round", type=int, default=1)
    at = lsub.add_parser("add-tried")
    at.add_argument("--round", type=int, required=True)
    at.add_argument("--summary", required=True)
    at.add_argument("--error-sig", default="")
    at.add_argument("--patch-id", default="")
    rn = lsub.add_parser("render")
    rn.add_argument("--max-facts", type=int, default=40)

    de = sub.add_parser("diagnose-escape")
    de.add_argument("--repo", required=True)
    de.add_argument("--task-id", required=True)
    de.add_argument("--worktree", default=None)
    de.add_argument("--owner", default="")
    de.add_argument("--batch-id", default="")
    de.add_argument("--spec-conflict", action="store_true")
    de.add_argument("--budget-remaining-pct", type=float, default=100.0)
    de.add_argument("--question-kind", default="")
    de.add_argument("--directive-json", default="")
    de.add_argument("--has-human-commits", action="store_true")
    de.add_argument("--maker-author-pattern", default="")
    de.add_argument("--json", action="store_true")

    pp = sub.add_parser("prepare-pivot")
    pp.add_argument("--repo", required=True)
    pp.add_argument("--worktree", required=True)
    pp.add_argument("--task-id", required=True)
    pp.add_argument("--base-sha", required=True)
    pp.add_argument("--root-cause-spec", default="")
    pp.add_argument("--owner", default="")
    pp.add_argument("--batch-id", default="")
    pp.add_argument("--maker-author-pattern", default="")
    pp.add_argument("--json", action="store_true")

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
        if args.cmd == "record-round":
            res = record_round(
                repo=args.repo,
                worktree=args.worktree,
                task_id=args.task_id,
                round_num=args.round,
                tier=args.tier,
                base_sha=args.base_sha,
                verdict_file=args.verdict_file,
                jira_key=args.jira_key,
                grade_score=args.grade_score,
                error_text=args.error_text,
                action_summary=args.action_summary,
                owner=args.owner,
                batch_id=args.batch_id,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(f"TRAJECTORY: round={res['round']} verdict={res['verdict']} decision={res['decision']} ({res['reason']})")
            return 0

        if args.cmd == "ledger":
            if args.lcmd == "add-fact":
                print(json.dumps(ledger_add_fact(args.repo, args.task_id, args.key, args.claim, args.grade, args.evidence, args.round)))
            elif args.lcmd == "add-false":
                print(json.dumps(ledger_add_false(args.repo, args.task_id, args.hypothesis, args.refuted_by, args.round)))
            elif args.lcmd == "add-tried":
                print(json.dumps(ledger_add_tried(args.repo, args.task_id, args.round, args.summary, args.error_sig, args.patch_id)))
            elif args.lcmd == "render":
                sys.stdout.write(render_anti_memo(args.repo, args.task_id, max_facts=args.max_facts))
            return 0

        if args.cmd == "diagnose-escape":
            directive = json.loads(args.directive_json) if args.directive_json else None
            res = diagnose_escape(
                repo=args.repo,
                task_id=args.task_id,
                worktree=args.worktree,
                owner=args.owner,
                batch_id=args.batch_id,
                spec_conflict=args.spec_conflict,
                budget_remaining_pct=args.budget_remaining_pct,
                question_kind=args.question_kind,
                directive=directive,
                has_human_commits=args.has_human_commits,
                maker_author_pattern=args.maker_author_pattern,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(f"ESCAPE-DIAG: path={res['escape_path']} persona={res['lateral_persona']} ({res['next_step']})")
            return 0

        if args.cmd == "prepare-pivot":
            res = prepare_pivot(
                repo=args.repo,
                worktree=args.worktree,
                task_id=args.task_id,
                base_sha=args.base_sha,
                root_cause_spec=args.root_cause_spec,
                owner=args.owner,
                batch_id=args.batch_id,
                maker_author_pattern=args.maker_author_pattern,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"PIVOT-READY: task={res['task_id']} head={res['clean_slate_head_sha']} "
                    f"brief={res['attempt2_brief_path']}"
                )
            return 0
    except LoopControllerError as exc:
        print(f"loop-controller: {exc}", file=sys.stderr)
        return exc.exit_code
    except ValueError as exc:
        print(f"loop-controller: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
