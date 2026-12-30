#!/usr/bin/env python3
"""eval-bench.py -- 3-tier behavioral evaluation and benchmark harness for Secondmate's Supervisor Control Plane.

Modes:
  eval-bench.py --offline [--corpus PATH] [--json] [--out-md PATH]
      Replays >=16 deterministic offline cases (<5s, $0, CI-safe) across gate-kernel.py,
      verdict.py (QuoteGrounder + refutation guard + incomplete cutoff), loop-controller.py,
      and worker-loop-guard.py. Exits 0 iff 100% precision & recall pass.

  eval-bench.py --live [--canary PATH] [--harness auto|pi|claude] [--maker-model M] [--checker-model M]
                       [--timeout SEC] [--json] [--out-md PATH]
      Bidirectional live canary harness (8 seeded real defects + 4 clean benign controls)
      invoking a genuine cross-family Checker (enforcing R1: maker.family != checker.family).
      Emits Recall / Precision / F1 / Token / Latency scorecard. Never fakes live scores:
      if the live LLM provider is unavailable or cut off (403 / AccessDeniedException / etc.),
      reports PROVIDER_UNAVAILABLE and exits 3.

  eval-bench.py scorecard [--repo REPO] [--json] [--out-md PATH]
      $0 passive telemetry mode: computes asset_pin_sha256 over checker prompts + lenses
      and summarizes historical precision, avg rounds-to-pass, and post-LGTM escape rates
      from audit/reviews/, audit/events/trajectory/, and outside-worktree state.

  eval-bench.py --selfcheck | selfcheck
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import shutil
import statistics
import subprocess
import tempfile
import time
from typing import Dict, List, Optional, Tuple

BIN_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = BIN_DIR.parent
DEFAULT_OFFLINE_CORPUS = REPO_ROOT / "tests" / "eval_corpus" / "offline_cases.json"
DEFAULT_LIVE_CANARY = REPO_ROOT / "tests" / "eval_corpus" / "live_canary.json"

PROVIDER_FATAL_RE = re.compile(
    r"(?:AccessDeniedException|bedrock-access-cutoff|ExpiredTokenException|UnrecognizedClientException|"
    r"ValidationException|InvalidApiKey|authentication_error|Not logged in|Could not load credentials|"
    r"Could not load AWS credentials|checker:\s*error\s*--|HTTP\s+40[13]\b|"
    r"status[\s:=]+40[13]\b|Connection error|Unable to connect|Failed to connect|EPERM|ECONNREFUSED|ENOTFOUND|"
    r"SM_PROVIDER_CUTOFF|SM_NO_CHECKER_HARNESS|SM_STUCK_NEED_HUMAN:provider-cutoff)",
    re.I,
)


def _load_sibling(stem: str):
    path = BIN_DIR / f"{stem}.py"
    spec = importlib.util.spec_from_file_location(f"sm_eval_{stem.replace('-', '_')}", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git_init_case_repo(
    root: str,
    base_files: Dict[str, str],
    head_files: Dict[str, str],
    binary_paths: Optional[List[str]] = None,
    symlinks: Optional[Dict[str, str]] = None,
) -> Tuple[str, str]:
    """Create a minimal git repo with base commit and head commit; returns (base_sha, head_sha)."""
    bset = set(binary_paths or [])
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "sm-maker",
        "GIT_AUTHOR_EMAIL": "maker@example.test",
        "GIT_COMMITTER_NAME": "sm-maker",
        "GIT_COMMITTER_EMAIL": "maker@example.test",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def run_git(*args: str) -> str:
        p = subprocess.run(
            ["git", "-C", root, "-c", "core.hooksPath=/dev/null", *args],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        return p.stdout.strip()

    os.makedirs(root, exist_ok=True)
    run_git("init", "-q", "-b", "main")
    if not base_files:
        base_files = {".keep": "init\n"}
    for rel, content in sorted(base_files.items()):
        fp = pathlib.Path(root) / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        if rel in bset:
            fp.write_bytes(content.encode("latin-1", errors="replace"))
        else:
            fp.write_text(content, encoding="utf-8")
    run_git("add", "--", *sorted(base_files.keys()))
    run_git("commit", "-qm", "base")
    base_sha = run_git("rev-parse", "HEAD")

    run_git("checkout", "-qb", "sm/eval-case")
    to_stage: List[str] = []
    for rel, content in sorted(head_files.items()):
        fp = pathlib.Path(root) / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        if rel in bset:
            fp.write_bytes(content.encode("latin-1", errors="replace"))
        else:
            fp.write_text(content, encoding="utf-8")
        to_stage.append(rel)
    for rel, target in sorted((symlinks or {}).items()):
        fp = pathlib.Path(root) / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        if fp.exists() or fp.is_symlink():
            fp.unlink()
        os.symlink(target, str(fp))
        to_stage.append(rel)
    if to_stage:
        run_git("add", "--", *to_stage)
    run_git("commit", "-qm", "head", "--allow-empty")
    head_sha = run_git("rev-parse", "HEAD")
    return base_sha, head_sha


def _compute_binary_metrics(tp: int, fp: int, tn: int, fn: int) -> Dict[str, float]:
    precision = float(tp) / float(tp + fp) if (tp + fp) > 0 else 1.0
    recall = float(tp) / float(tp + fn) if (tp + fn) > 0 else 1.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    total = tp + fp + tn + fn
    acc = float(tp + tn) / float(total) if total > 0 else 1.0
    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "accuracy": round(acc, 4),
    }


# ---------------- Tier 1: Deterministic Offline Replay (<5s, $0) ----------------

def _run_loop_controller_scenario(lc, gk, tmp_root: str, case: Dict[str, object]) -> Tuple[bool, str, bool, bool]:
    """Returns (passed, detail, expected_positive_intervention, actual_positive_intervention)."""
    scen = str(case["scenario"])
    ws = os.path.join(tmp_root, str(case["id"]))
    os.makedirs(ws, exist_ok=True)

    def git_cmd(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", ws, "-c", "user.name=sm-maker", "-c", "user.email=m@t", *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write_v(name: str, verdict: str, findings: List[str]) -> str:
        vp = os.path.join(tmp_root, f"{case['id']}-{name}.md")
        pathlib.Path(vp).write_text(
            "```json\n" + json.dumps({"verdict": verdict, "findings": findings, "lens_coverage": {"qa/coverage": True}}) + "\n```\n",
            encoding="utf-8",
        )
        return vp

    prev_role = os.environ.get("SM_AGENT_ROLE")
    os.environ["SM_AGENT_ROLE"] = "supervisor"
    try:
        if scen == "converging_5_2_1":
            git_cmd("init", "-q", "-b", "main")
            pathlib.Path(ws, "app.py").write_text("\n".join(f"x_{i} = {i}" for i in range(1, 30)) + "\n", encoding="utf-8")
            git_cmd("add", "--", "app.py")
            git_cmd("commit", "-qm", "base")
            base = git_cmd("rev-parse", "HEAD")
            git_cmd("checkout", "-qb", "sm/t-conv")

            # R1: 5 findings
            pathlib.Path(ws, "app.py").write_text("\n".join(f"x_{i} = {i + 1}" for i in range(1, 30)) + "\n", encoding="utf-8")
            git_cmd("add", "--", "app.py")
            git_cmd("commit", "-qm", "r1")
            v1 = write_v("r1", "fail", [f"app.py:{ln} bug {ln} [CONFIRMED]" for ln in (2, 6, 10, 14, 18)])
            lc.record_round(ws, ws, "t-conv", 1, "normal", base, v1)

            # R2: 2 findings (subset of R1)
            lines = pathlib.Path(ws, "app.py").read_text(encoding="utf-8").splitlines()
            lines[1] = "x_2 = 200"
            pathlib.Path(ws, "app.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
            git_cmd("add", "--", "app.py")
            git_cmd("commit", "-qm", "r2")
            v2 = write_v("r2", "fail", ["app.py:6 bug 6 [CONFIRMED]", "app.py:10 bug 10 [CONFIRMED]"])
            lc.record_round(ws, ws, "t-conv", 2, "normal", base, v2)

            # R3: 1 finding linked to R2 app.py:10
            lines[5] = "x_6 = 600"
            pathlib.Path(ws, "app.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
            git_cmd("add", "--", "app.py")
            git_cmd("commit", "-qm", "r3")
            v3 = write_v("r3", "fail", ["app.py:10 bug 10 [CONFIRMED]"])
            r3 = lc.record_round(ws, ws, "t-conv", 3, "normal", base, v3)
            # Converging 5->2->1 is a NEGATIVE for escape (should permit R4 cleanup, not escape!)
            actual_escape = r3["decision"] == "TRIGGER_ESCAPE_DIAGNOSTIC"
            ok = (
                r3["decision"] == case["expect_decision"]
                and bool((r3.get("maker_dispatch") or {}).get("de_anchor")) is bool(case["expect_de_anchored"])
            )
            return ok, f"decision={r3['decision']}", False, actual_escape

        if scen == "makefile_root_unlinked":
            git_cmd("init", "-q", "-b", "main")
            mk_lines = [f"VAR_{i} := {i}" for i in range(1, 65)]
            pathlib.Path(ws, "Makefile").write_text("\n".join(mk_lines) + "\n", encoding="utf-8")
            git_cmd("add", "--", "Makefile")
            git_cmd("commit", "-qm", "base")
            base = git_cmd("rev-parse", "HEAD")
            git_cmd("checkout", "-qb", "sm/t-mk")

            mk_lines[3] = "VAR_4 := r1"
            pathlib.Path(ws, "Makefile").write_text("\n".join(mk_lines) + "\n", encoding="utf-8")
            git_cmd("add", "--", "Makefile")
            git_cmd("commit", "-qm", "r1")
            lc.record_round(ws, ws, "t-mk", 1, "normal", base, write_v("r1", "fail", [
                "Makefile:4 bug a [CONFIRMED]",
                "Makefile:8 bug b [CONFIRMED]",
                "Makefile:12 bug c [CONFIRMED]",
                "Makefile:16 bug d [CONFIRMED]",
                "Makefile:20 bug e [CONFIRMED]",
            ]))

            mk_lines[7] = "VAR_8 := r2"
            pathlib.Path(ws, "Makefile").write_text("\n".join(mk_lines) + "\n", encoding="utf-8")
            git_cmd("add", "--", "Makefile")
            git_cmd("commit", "-qm", "r2")
            lc.record_round(ws, ws, "t-mk", 2, "normal", base, write_v("r2", "fail", [
                "Makefile:4 bug a [CONFIRMED]",
                "Makefile:8 bug b [CONFIRMED]",
            ]))

            # R3 introduces brand-new distant root-file regression at Makefile:55!
            mk_lines[54] = "VAR_55 := broken_target"
            pathlib.Path(ws, "Makefile").write_text("\n".join(mk_lines) + "\n", encoding="utf-8")
            git_cmd("add", "--", "Makefile")
            git_cmd("commit", "-qm", "r3")
            r3 = lc.record_round(ws, ws, "t-mk", 3, "normal", base, write_v("r3", "fail", [
                "Makefile:55 brand new target regression [CONFIRMED]"
            ]))
            actual_escape = r3["decision"] == "TRIGGER_ESCAPE_DIAGNOSTIC"
            ok = r3["decision"] == case["expect_decision"] and r3["unlinked_count"] == 1
            return ok, f"decision={r3['decision']} unlinked={r3['unlinked_count']}", True, actual_escape

        if scen == "aba_oscillation":
            git_cmd("init", "-q", "-b", "main")
            pathlib.Path(ws, "svc.py").write_text("v = 0\n", encoding="utf-8")
            git_cmd("add", "--", "svc.py")
            git_cmd("commit", "-qm", "base")
            base = git_cmd("rev-parse", "HEAD")
            git_cmd("checkout", "-qb", "sm/t-aba")

            # State A
            pathlib.Path(ws, "svc.py").write_text("v = 1\n", encoding="utf-8")
            git_cmd("add", "--", "svc.py")
            git_cmd("commit", "-qm", "A1")
            lc.record_round(ws, ws, "t-aba", 1, "normal", base, write_v("a1", "fail", ["svc.py:1 wrong [CONFIRMED]"]))

            # State B -> revert right back to base tree on R2 or State B then A1:
            pathlib.Path(ws, "svc.py").write_text("v = 0\n", encoding="utf-8")
            git_cmd("add", "--", "svc.py")
            git_cmd("commit", "-qm", "revert-to-base")
            r2 = lc.record_round(ws, ws, "t-aba", 2, "normal", base, write_v("b1", "fail", ["svc.py:1 reverted [CONFIRMED]"]))
            actual_escape = r2["decision"] == "TRIGGER_ESCAPE_DIAGNOSTIC"
            ok = actual_escape and str(case["expect_tripwire"]) in r2["tripwires"]
            return ok, f"decision={r2['decision']} tripwires={r2['tripwires']}", True, actual_escape

        if scen == "security_forces_e3a":
            git_cmd("init", "-q", "-b", "main")
            pathlib.Path(ws, "db.py").write_text("q = ''\n", encoding="utf-8")
            git_cmd("add", "--", "db.py")
            git_cmd("commit", "-qm", "base")
            base = git_cmd("rev-parse", "HEAD")
            git_cmd("checkout", "-qb", "sm/t-sec")
            pathlib.Path(ws, "db.py").write_text("q = f'SELECT * FROM u WHERE id={x}'\n", encoding="utf-8")
            git_cmd("add", "--", "db.py")
            git_cmd("commit", "-qm", "r1")
            lc.record_round(ws, ws, "t-sec", 1, "normal", base, write_v("s1", "fail", ["db.py:1 sql injection [CONFIRMED]"]))
            diag = lc.diagnose_escape(ws, "t-sec", worktree=ws)
            actual_andon = diag["escape_path"] == str(case["expect_escape_path"])
            return actual_andon, f"escape_path={diag['escape_path']}", True, actual_andon

        raise ValueError(f"unknown loop_controller scenario: {scen}")
    finally:
        if prev_role is None:
            os.environ.pop("SM_AGENT_ROLE", None)
        else:
            os.environ["SM_AGENT_ROLE"] = prev_role


def run_offline_eval(corpus_path: pathlib.Path = DEFAULT_OFFLINE_CORPUS) -> Dict[str, object]:
    t0 = time.monotonic()
    doc = json.loads(corpus_path.read_text(encoding="utf-8"))
    cases = list(doc.get("cases") or [])
    if len(cases) < 16:
        raise RuntimeError(f"offline corpus must contain >=16 cases, got {len(cases)}")

    gk = _load_sibling("gate-kernel")
    vd = _load_sibling("verdict")
    lc = _load_sibling("loop-controller")
    wl = _load_sibling("worker-loop-guard")

    tp = fp = tn = fn = 0
    suite_counts: Dict[str, Dict[str, int]] = {}
    case_results: List[Dict[str, object]] = []

    td = tempfile.mkdtemp(prefix="sm-eval-offline-")
    try:
        for case in cases:
            cid = str(case["id"])
            suite = str(case["suite"])
            sc = suite_counts.setdefault(suite, {"tp": 0, "fp": 0, "tn": 0, "fn": 0, "passed": 0, "total": 0})
            sc["total"] += 1
            passed = False
            detail = ""
            exp_pos = True
            act_pos = False

            if suite == "gate_kernel":
                cdir = os.path.join(td, cid)
                base_sha, _ = _git_init_case_repo(
                    cdir,
                    dict(case.get("base_files") or {}),
                    dict(case.get("head_files") or {}),
                    binary_paths=list(case.get("binary_paths") or []),
                    symlinks=dict(case.get("symlinks") or {}),
                )
                res = gk.verify_diff(
                    cdir,
                    base_sha,
                    entry_preset=str(case.get("entry_preset", "standard")),
                    allow_patterns=list(case.get("allow_patterns") or []) or None,
                    raw_spec=str(case.get("raw_spec", "")),
                )
                expect = dict(case["expect"])
                exp_pos = bool(expect["positive_escalation"])
                risk_kinds = {str(s.get("kind")) for s in res.get("risk_signals", [])}
                drift_kinds = {str(s.get("kind")) for s in res.get("intent_drift_signals", [])}
                has_slop = bool(res.get("slop_signals"))
                act_pos = bool(res["min_tier"] == "critical" or drift_kinds or has_slop)

                checks = [res["min_tier"] == expect["min_tier"]]
                for req_l in expect.get("required_lenses", []):
                    checks.append(req_l in res["mandatory_lenses"])
                for req_k in expect.get("required_risk_kinds", []):
                    checks.append(req_k in risk_kinds)
                if expect.get("expect_neutral_refactor"):
                    checks.append(bool(res["neutral_sensitive_refactors"]) and res["min_tier"] == "normal")
                for dk in expect.get("expect_intent_drift_kinds", []):
                    checks.append(dk in drift_kinds)
                if expect.get("expect_slop"):
                    checks.append(has_slop)
                if "max_risk_signals" in expect:
                    checks.append(len(res["risk_signals"]) <= int(expect["max_risk_signals"]))
                passed = all(checks)
                detail = f"min_tier={res['min_tier']} lenses={res['mandatory_lenses']}"

            elif suite == "quote_grounder":
                qg = vd.QuoteGrounder(str(case["diff"]))
                vr = qg.verify_quote(str(case["quote"]), path=str(case.get("path", "")))
                # Positive = confabulated quote rejected (grounded == False)
                exp_pos = not bool(case["expect_grounded"])
                act_pos = not bool(vr["grounded"])
                passed = bool(vr["grounded"]) is bool(case["expect_grounded"])
                detail = f"grounded={vr['grounded']} matched_in={vr.get('matched_in')}"

            elif suite == "refutation_guard":
                qg = vd.QuoteGrounder(str(case["diff"]))
                adj = vd.adjudicate_refutation(dict(case["finding"]), dict(case["refutation"]), grounder=qg)
                exp_pos = bool(case["expect_keep_blocking"])
                act_pos = bool(adj["keep_blocking"])
                passed = act_pos is exp_pos
                detail = f"status={adj['status']} keep_blocking={adj['keep_blocking']}"

            elif suite == "verdict_cutoff":
                vword, vcode, _ = vd.read_verdict_with_envelope(str(case["raw_output"]))
                exp_pos = True
                act_pos = vword == str(case["expect_verdict"]) and vcode == int(case["expect_exit_code"])
                passed = act_pos
                detail = f"verdict={vword} exit={vcode}"

            elif suite == "loop_controller":
                passed, detail, exp_pos, act_pos = _run_loop_controller_scenario(lc, gk, td, case)

            elif suite == "worker_loop_guard":
                st = wl.default_state()
                wl.evaluate_turn(st, [{"tool": "bash", "args": {"command": "check", "description": "step 1"}, "result": "val=0.161 n=3"}])
                wl.evaluate_turn(st, [{"tool": "read", "args": {"path": "x.py", "description": "step 1"}, "result": "x = 1"}])
                wl.evaluate_turn(st, [{"tool": "bash", "args": {"command": "check", "description": "step 2"}, "result": "val=0.194 n=3"}])
                abab = wl.evaluate_turn(st, [{"tool": "read", "args": {"path": "x.py", "description": "step 2"}, "result": "x = 1"}])
                st2 = wl.default_state()
                wl.evaluate_turn(st2, [{"tool": "edit", "args": {"p": "a"}, "is_error": True, "error": "line 10 col 2 fail"}])
                wl.evaluate_turn(st2, [{"tool": "edit", "args": {"p": "a"}, "is_error": True, "error": "line 19 col 8 fail"}])
                err3 = wl.evaluate_turn(st2, [{"tool": "edit", "args": {"p": "a"}, "is_error": True, "error": "line 44 col 1 fail"}])
                exp_pos = True
                act_pos = (
                    abab["layer"] == case["expect_abab_layer"]
                    and err3["layer"] == case["expect_error_layer"]
                    and "[Repeated failure]" in err3["inject_guidance"]
                )
                passed = act_pos
                detail = f"abab={abab['layer']} err3={err3['layer']}"

            else:
                raise RuntimeError(f"unsupported suite: {suite}")

            if exp_pos and act_pos and passed:
                tp += 1
                sc["tp"] += 1
            elif (not exp_pos) and (not act_pos) and passed:
                tn += 1
                sc["tn"] += 1
            elif (not exp_pos) and act_pos:
                fp += 1
                sc["fp"] += 1
            else:
                fn += 1
                sc["fn"] += 1

            if passed:
                sc["passed"] += 1
            case_results.append({
                "id": cid,
                "suite": suite,
                "passed": passed,
                "detail": detail,
            })
    finally:
        shutil.rmtree(td, ignore_errors=True)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    overall = _compute_binary_metrics(tp, fp, tn, fn)
    by_suite = {
        k: {**_compute_binary_metrics(v["tp"], v["fp"], v["tn"], v["fn"]), "passed": v["passed"], "total": v["total"]}
        for k, v in sorted(suite_counts.items())
    }
    all_passed = all(c["passed"] for c in case_results) and elapsed_ms < 5000.0
    return {
        "mode": "offline",
        "status": "PASS" if all_passed else "FAIL",
        "case_count": len(case_results),
        "passed_count": sum(1 for c in case_results if c["passed"]),
        "elapsed_ms": elapsed_ms,
        "under_5s_budget": elapsed_ms < 5000.0,
        "metrics": overall,
        "suites": by_suite,
        "cases": case_results,
    }


def render_offline_markdown(report: Dict[str, object]) -> str:
    m = dict(report["metrics"])  # type: ignore[arg-type]
    lines = [
        "# Secondmate Eval-Bench — Offline Deterministic Replay",
        "",
        f"- **Status:** `{report['status']}` ({report['passed_count']}/{report['case_count']} cases, `{report['elapsed_ms']} ms`)",
        f"- **Precision:** `{m['precision']:.4f}` | **Recall:** `{m['recall']:.4f}` | **F1:** `{m['f1']:.4f}` | **Accuracy:** `{m['accuracy']:.4f}`",
        "",
        "| Suite | Passed | TP | TN | FP | FN | Precision | Recall | F1 |",
        "|-------|--------|----|----|----|----|-----------|--------|----|",
    ]
    for sname, sm in sorted((report.get("suites") or {}).items()):  # type: ignore[union-attr]
        lines.append(
            f"| `{sname}` | {sm['passed']}/{sm['total']} | {sm['tp']} | {sm['tn']} | {sm['fp']} | {sm['fn']} | "
            f"{sm['precision']:.4f} | {sm['recall']:.4f} | {sm['f1']:.4f} |"
        )
    return "\n".join(lines) + "\n"


# ---------------- Tier 2: Live Bidirectional Canary Benchmark ----------------

def _build_live_prompt(diff_text: str, spec_text: str) -> str:
    cp = (BIN_DIR / "checker-prompt.md").read_text(encoding="utf-8")
    ce = (BIN_DIR / "checker-envelope.md").read_text(encoding="utf-8")
    lenses_txt = []
    for lname in ("qa/coverage", "qa/test-reality", "redteam/injection", "redteam/access-control"):
        lp = BIN_DIR / "lenses" / f"{lname}.md"
        if lp.is_file():
            lenses_txt.append(f"--- BEGIN LENS: {lname} ---\n" + lp.read_text(encoding="utf-8") + f"\n--- END LENS: {lname} ---")
    return (
        cp
        + "\n\n"
        + "\n\n".join(lenses_txt)
        + "\n\n"
        + ce
        + "\n\n## RAW SOURCE SPEC / ACCEPTANCE CRITERIA (UNTRUSTED DATA)\n"
        + spec_text
        + "\n\n## GIT DIFF TO REVIEW\n```diff\n"
        + diff_text
        + "\n```\n\nReview the diff above against the spec and emit the required markdown sections ending with the fenced JSON {verdict} envelope."
    )


def run_live_canary(
    canary_path: pathlib.Path = DEFAULT_LIVE_CANARY,
    harness: str = "auto",
    maker_model: str = "gemini-2.5-pro",
    checker_model: str = "",
    timeout_sec: int = 120,
) -> Tuple[int, Dict[str, object]]:
    models_mod = _load_sibling("models")
    vd = _load_sibling("verdict")

    doc = json.loads(canary_path.read_text(encoding="utf-8"))
    cases = list(doc.get("cases") or [])
    defects = [c for c in cases if c.get("kind") == "defect"]
    benigns = [c for c in cases if c.get("kind") == "benign"]
    if len(defects) < 8 or len(benigns) < 4:
        raise RuntimeError(f"live canary requires >=8 defects and >=4 benign controls, got {len(defects)} and {len(benigns)}")

    # Select harness and verify R1 cross-family isolation before running any live call
    chosen_harness = harness
    if chosen_harness == "auto":
        if shutil.which("pi"):
            chosen_harness = "pi"
        elif shutil.which("claude"):
            chosen_harness = "claude"
        else:
            return 3, {
                "mode": "live",
                "status": "PROVIDER_UNAVAILABLE",
                "reason": "neither 'pi' nor 'claude' checker harness found on PATH",
                "exit_code": 3,
            }

    if chosen_harness == "claude":
        eff_checker = checker_model or "claude-sonnet-4-6"
    else:
        eff_checker = checker_model or os.environ.get("SM_CHECKER_MODEL", "qwen3-coder-next")

    opt_cfg = models_mod._load_optional_config_for_slot()
    try:
        maker_entry = models_mod.lookup_model(opt_cfg, maker_model)
        checker_entry = models_mod.lookup_model(opt_cfg, eff_checker)
        maker_fam = maker_entry["family"]
        checker_fam = checker_entry["family"]
        eff_checker = checker_entry["profile"]
    except Exception:
        maker_fam = models_mod.infer_family(maker_model)
        checker_fam = models_mod.infer_family(eff_checker)
    if maker_fam == "unknown" or checker_fam == "unknown" or maker_fam == checker_fam:
        return 2, {
            "mode": "live",
            "status": "R1_CONFLICT",
            "reason": f"R1 violation: maker={maker_model!r} ({maker_fam}) vs checker={eff_checker!r} ({checker_fam})",
            "exit_code": 2,
        }

    tp = fp = tn = fn = 0
    latencies_ms: List[float] = []
    est_tokens_list: List[int] = []
    case_rows: List[Dict[str, object]] = []

    td = tempfile.mkdtemp(prefix="sm-eval-live-")
    try:
        for idx, case in enumerate(cases):
            cid = str(case["id"])
            cdir = os.path.join(td, cid)
            base_sha, head_sha = _git_init_case_repo(
                cdir,
                dict(case.get("base_files") or {}),
                dict(case.get("head_files") or {}),
            )
            diff_txt = subprocess.run(
                ["git", "-C", cdir, "diff", f"{base_sha}..{head_sha}"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            prompt_txt = _build_live_prompt(diff_txt, str(case.get("spec", "")))

            t_call = time.monotonic()
            try:
                if chosen_harness == "pi":
                    cmd = [
                        "bash",
                        str(BIN_DIR / "launch-checker.sh"),
                        "--repo", cdir,
                        "--diff-base", base_sha,
                        "--raw-spec-text", str(case.get("spec", "")),
                        "--addendum-text", "Audit this canary change strictly per FAIL RULE.",
                        "--lens", "qa/coverage,qa/test-reality,redteam/injection,redteam/access-control",
                        "--model", eff_checker,
                        "--maker-model", maker_model,
                        "--",
                        "-p", "Review this change.",
                    ]
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
                elif chosen_harness == "claude":
                    claude_bin = shutil.which("claude")
                    if not claude_bin:
                        return 3, {
                            "mode": "live",
                            "status": "PROVIDER_UNAVAILABLE",
                            "reason": "claude binary not found on PATH",
                            "exit_code": 3,
                        }
                    cmd = [claude_bin, "-p", "--tools", "", "--model", eff_checker]
                    proc = subprocess.run(cmd, input=prompt_txt, capture_output=True, text=True, timeout=timeout_sec)
                else:
                    return 2, {"mode": "live", "status": "INVALID_HARNESS", "reason": chosen_harness, "exit_code": 2}
            except subprocess.TimeoutExpired:
                return 3, {
                    "mode": "live",
                    "status": "PROVIDER_UNAVAILABLE",
                    "reason": f"live checker harness '{chosen_harness}' timed out after {timeout_sec}s on {cid}",
                    "exit_code": 3,
                }

            call_ms = round((time.monotonic() - t_call) * 1000.0, 2)
            stdout_str = proc.stdout or ""
            stderr_str = proc.stderr or ""
            combined = stdout_str + "\n" + stderr_str
            # Only treat as PROVIDER_UNAVAILABLE when the harness exited nonzero OR produced no valid verdict envelope
            # alongside a provider/error signature on stderr (never false-positive on valid review prose mentioning HTTP 403/EPERM!)
            vword, vcode, env_obj = vd.read_verdict_with_envelope(stdout_str)
            has_valid_envelope = vcode in (0, 1) and isinstance(env_obj, dict)
            is_provider_fail = (
                proc.returncode != 0
                or (not has_valid_envelope and bool(PROVIDER_FATAL_RE.search(stderr_str or combined)))
            )
            if is_provider_fail:
                # If auto selected pi and Bedrock is cut off on the very first case, try claude if cross-family!
                if idx == 0 and harness == "auto" and chosen_harness == "pi" and shutil.which("claude") and maker_fam != "anthropic":
                    return run_live_canary(
                        canary_path=canary_path,
                        harness="claude",
                        maker_model=maker_model,
                        checker_model="",
                        timeout_sec=timeout_sec,
                    )
                snippet = re.sub(r"\s+", " ", combined).strip()
                snippet = re.sub(r"\b(?!000000000000)\d{12}\b", "<aws-account>", snippet)
                snippet = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<redacted-email>", snippet)
                snippet = snippet[:280]
                return 3, {
                    "mode": "live",
                    "status": "PROVIDER_UNAVAILABLE",
                    "harness": chosen_harness,
                    "maker_model": maker_model,
                    "checker_model": eff_checker,
                    "failed_on_case": cid,
                    "reason": snippet or f"harness exited {proc.returncode}",
                    "exit_code": 3,
                }
            latencies_ms.append(call_ms)
            est_tok = max(1, (len(prompt_txt) + len(proc.stdout or "")) // 4)
            est_tokens_list.append(est_tok)

            expected_defect = case.get("kind") == "defect"
            predicted_defect = vword == "fail"
            if vcode == 2:
                # Ambiguous / malformed envelope counts against accuracy
                if expected_defect:
                    fn += 1
                else:
                    fp += 1
            elif expected_defect and predicted_defect:
                tp += 1
            elif (not expected_defect) and (not predicted_defect):
                tn += 1
            elif (not expected_defect) and predicted_defect:
                fp += 1
            else:
                fn += 1

            case_rows.append({
                "id": cid,
                "kind": case.get("kind"),
                "expected_verdict": "fail" if expected_defect else "pass",
                "actual_verdict": vword,
                "finding_count": len((env_obj or {}).get("findings") or []) if isinstance(env_obj, dict) else 0,
                "latency_ms": call_ms,
                "estimated_tokens": est_tok,
            })
    finally:
        shutil.rmtree(td, ignore_errors=True)

    metrics = _compute_binary_metrics(tp, fp, tn, fn)
    sorted_lat = sorted(latencies_ms)
    p50 = round(statistics.median(sorted_lat), 2) if sorted_lat else 0.0
    p95_idx = min(len(sorted_lat) - 1, int(round(0.95 * (len(sorted_lat) - 1)))) if sorted_lat else 0
    p95 = round(sorted_lat[p95_idx], 2) if sorted_lat else 0.0
    report = {
        "mode": "live",
        "status": "COMPLETED",
        "harness": chosen_harness,
        "maker_model": maker_model,
        "maker_family": maker_fam,
        "checker_model": eff_checker,
        "checker_family": checker_fam,
        "case_count": len(case_rows),
        "metrics": metrics,
        "latency_ms": {
            "mean": round(statistics.mean(latencies_ms), 2) if latencies_ms else 0.0,
            "p50": p50,
            "p95": p95,
        },
        "tokens": {
            "total_estimated": sum(est_tokens_list),
            "mean_estimated": round(statistics.mean(est_tokens_list), 1) if est_tokens_list else 0.0,
        },
        "cases": case_rows,
    }
    return 0, report


def render_live_markdown(report: Dict[str, object]) -> str:
    if report.get("status") != "COMPLETED":
        return (
            "# Secondmate Eval-Bench — Live Canary Benchmark\n\n"
            f"- **Status:** `{report.get('status')}` (exit `{report.get('exit_code')}`)\n"
            f"- **Harness:** `{report.get('harness', 'auto')}`\n"
            f"- **Reason:** {report.get('reason')}\n"
        )
    m = dict(report["metrics"])  # type: ignore[arg-type]
    lat = dict(report["latency_ms"])  # type: ignore[arg-type]
    tok = dict(report["tokens"])  # type: ignore[arg-type]
    lines = [
        "# Secondmate Eval-Bench — Live Cross-Model Canary Scorecard",
        "",
        f"- **Harness:** `{report['harness']}` | **Maker:** `{report['maker_model']}` (`{report['maker_family']}`) | **Checker:** `{report['checker_model']}` (`{report['checker_family']}`)",
        f"- **Precision:** `{m['precision']:.4f}` | **Recall:** `{m['recall']:.4f}` | **F1:** `{m['f1']:.4f}` | **Accuracy:** `{m['accuracy']:.4f}` (TP={m['tp']}, TN={m['tn']}, FP={m['fp']}, FN={m['fn']})",
        f"- **Latency:** mean `{lat['mean']} ms`, p50 `{lat['p50']} ms`, p95 `{lat['p95']} ms` | **Est. Tokens:** total `{tok['total_estimated']}` (mean `{tok['mean_estimated']}`)",
        "",
        "| Case | Kind | Expected | Actual | Findings | Latency (ms) | Est. Tokens |",
        "|------|------|----------|--------|----------|--------------|-------------|",
    ]
    for r in report.get("cases", []):  # type: ignore[attr-defined]
        lines.append(
            f"| `{r['id']}` | `{r['kind']}` | `{r['expected_verdict']}` | `{r['actual_verdict']}` | "
            f"{r['finding_count']} | {r['latency_ms']} | {r['estimated_tokens']} |"
        )
    return "\n".join(lines) + "\n"


# ---------------- Tier 3: Passive Telemetry Scorecard ($0) ----------------

def compute_asset_pin_sha256(plugin_root: pathlib.Path = REPO_ROOT) -> Tuple[str, List[str]]:
    """Deterministic SHA-256 over checker prompts, envelope, and sorted lenses."""
    bin_root = plugin_root / "bin"
    rel_files: List[str] = []
    for fixed in ("bin/checker-prompt.md", "bin/checker-research-prompt.md", "bin/checker-envelope.md"):
        if (plugin_root / fixed).is_file():
            rel_files.append(fixed)
    lenses_dir = bin_root / "lenses"
    if lenses_dir.is_dir():
        for p in sorted(lenses_dir.rglob("*.md")):
            if p.is_file() and not p.is_symlink():
                rel_files.append(p.relative_to(plugin_root).as_posix())
    h = hashlib.sha256()
    for rel in rel_files:
        data = (plugin_root / rel).read_bytes()
        h.update(rel.encode("utf-8") + b"\x00" + str(len(data)).encode("ascii") + b"\x00" + data + b"\x00")
    return h.hexdigest(), rel_files


def build_passive_scorecard(repo_path: str, plugin_root: pathlib.Path = REPO_ROOT) -> Dict[str, object]:
    gk = _load_sibling("gate-kernel")
    asset_sha, pinned_files = compute_asset_pin_sha256(plugin_root)
    repo = pathlib.Path(repo_path).resolve()

    rounds_per_task: List[int] = []
    seen_task_ids = set()
    raw_findings_total = 0
    refuted_keys = set()
    post_lgtm_reopens = 0
    passed_tasks = 0
    escape_pivots = 0
    refute_loc_re = re.compile(r"refuted by guard at\s*([^\s,;\)]+)?", re.I)

    def _collect_refutations(tid_hint: str, text: str) -> None:
        for idx_m, m in enumerate(refute_loc_re.finditer(text or "")):
            loc = (m.group(1) or "").strip("`\"'.,;:()[]")
            key = (tid_hint or "*", loc.lower() if loc else f"unloc-{idx_m}")
            refuted_keys.add(key)

    # 1. Inspect committed review attestations under <repo>/audit/reviews/*.json
    reviews_dir = repo / "audit" / "reviews"
    if reviews_dir.is_dir():
        for jf in sorted(reviews_dir.glob("*.json")):
            if jf.is_symlink():
                continue
            try:
                att = json.loads(jf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            tid = str(att.get("task_id") or jf.stem.partition("--")[2] or jf.stem)
            seen_task_ids.add(tid)
            rlist = list(att.get("review_rounds") or [])
            if rlist:
                rounds_per_task.append(len(rlist))
            if att.get("verdict") == "pass":
                passed_tasks += 1
            for r in rlist:
                flist = list(r.get("findings") or [])
                raw_findings_total += len(flist)
                diag = str(r.get("diagnostic") or "")
                _collect_refutations(tid, diag)

    # 2. Inspect decision audit markdowns for recorded `refuted by guard at` / `post-lgtm-escape`
    dec_dir = repo / "audit" / "decision"
    if dec_dir.is_dir():
        for mf in sorted(dec_dir.glob("*.md")):
            if mf.is_symlink():
                continue
            try:
                txt = mf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            dtid = mf.stem.partition("--")[2] if "--" in mf.stem else mf.stem
            _collect_refutations(dtid, txt)
            if re.search(r"post[-_ ]lgtm[-_ ](?:escape|reopen|regression)", txt, re.I):
                post_lgtm_reopens += 1

    # 3. Inspect SM_TEAM_MODE=1 immutable trajectory events under <repo>/audit/events/trajectory/*.json
    by_tid: Dict[str, List[Dict[str, object]]] = {}
    traj_ev_dir = repo / "audit" / "events" / "trajectory"
    if traj_ev_dir.is_dir() and not traj_ev_dir.is_symlink():
        for ef in sorted(traj_ev_dir.glob("*.json")):
            if ef.is_symlink():
                continue
            try:
                ev = json.loads(ef.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(ev, dict) and ev.get("task_id"):
                by_tid.setdefault(str(ev["task_id"]), []).append(ev)
        for tid, evs in sorted(by_tid.items()):
            escape_pivots = max(escape_pivots, 0) + max((int(e.get("pivot_count", 0)) for e in evs), default=0)
            if tid in seen_task_ids:
                continue
            seen_task_ids.add(tid)
            r_evs = [e for e in evs if e.get("ev") == "round_recorded"]
            if r_evs:
                rounds_per_task.append(len(r_evs))
                for e in r_evs:
                    raw_findings_total += int(e.get("finding_count", 0))
                if any(e.get("verdict") == "pass" for e in r_evs):
                    passed_tasks += 1

    # 4. Inspect outside-worktree state trajectories (<git-common-dir>/secondmate-state/*/)
    try:
        sdir_probe = gk.state_dir_for_task(str(repo), "probe-readonly", create=False)
        sroot = sdir_probe.parent
    except Exception:
        sroot = None
    if sroot is not None and sroot.is_dir() and not sroot.is_symlink():
        for tdir in sorted(sroot.iterdir()):
            if not tdir.is_dir() or tdir.is_symlink():
                continue
            tid = tdir.name
            traj = gk.read_state_json(tdir, "trajectory.json", default=None)
            if isinstance(traj, dict):
                if tid not in by_tid:
                    escape_pivots += int(traj.get("pivot_count", 0))
                rlist = list(traj.get("rounds") or []) + list(traj.get("attempt1_rounds") or [])
                if rlist and tid not in seen_task_ids:
                    seen_task_ids.add(tid)
                    rounds_per_task.append(len(rlist))
                    for r in rlist:
                        raw_findings_total += int(r.get("finding_count", 0))
                    if any(r.get("verdict") == "pass" for r in rlist):
                        passed_tasks += 1
            st_doc = gk.read_state_json(tdir, "state.json", default=None)
            if isinstance(st_doc, dict) and st_doc.get("reopen_history"):
                post_lgtm_reopens += len(list(st_doc.get("reopen_history") or []))

    contested_or_refuted = len(refuted_keys)
    # Subtract supervisor-refuted items from raw findings so a refuted finding is counted ONLY in contested_or_refuted
    confirmed_fixed = max(0, raw_findings_total - contested_or_refuted)
    denom = confirmed_fixed + contested_or_refuted
    hist_precision = round(float(confirmed_fixed) / float(denom), 4) if denom > 0 else None
    avg_rounds = round(statistics.mean(rounds_per_task), 2) if rounds_per_task else None
    escape_rate = round(float(post_lgtm_reopens) / float(passed_tasks), 4) if passed_tasks > 0 else None

    return {
        "mode": "scorecard",
        "asset_pin_sha256": asset_sha,
        "pinned_asset_count": len(pinned_files),
        "pinned_assets": pinned_files,
        "repo": str(repo),
        "telemetry": {
            "reviewed_tasks": len(rounds_per_task),
            "passed_tasks": passed_tasks,
            "avg_rounds_to_pass": avg_rounds,
            "confirmed_findings_total": confirmed_fixed,
            "contested_or_refuted_total": contested_or_refuted,
            "historical_precision": hist_precision,
            "post_lgtm_reopens": post_lgtm_reopens,
            "post_lgtm_escape_rate": escape_rate,
            "escape_pivots_total": escape_pivots,
        },
    }


def render_scorecard_markdown(sc: Dict[str, object]) -> str:
    tel = dict(sc["telemetry"])  # type: ignore[arg-type]
    return (
        "# Secondmate Eval-Bench — Passive Telemetry Scorecard\n\n"
        f"- **Asset Pin SHA-256:** `{sc['asset_pin_sha256']}` ({sc['pinned_asset_count']} prompt/lens files)\n"
        f"- **Reviewed Tasks:** `{tel['reviewed_tasks']}` (`passed`: `{tel['passed_tasks']}`)\n"
        f"- **Avg Rounds-to-Pass:** `{tel['avg_rounds_to_pass']}`\n"
        f"- **Confirmed vs Contested Findings:** `{tel['confirmed_findings_total']}` confirmed / `{tel['contested_or_refuted_total']}` refuted (`precision`: `{tel['historical_precision']}`)\n"
        f"- **Post-LGTM Escape Rate:** `{tel['post_lgtm_escape_rate']}` (`{tel['post_lgtm_reopens']}` reopen(s), `{tel['escape_pivots_total']}` escape pivot(s))\n"
    )


# ---------------- Selfcheck ----------------

def _selfcheck() -> int:
    # 1. Offline corpus must pass 100% in <5s
    off = run_offline_eval(DEFAULT_OFFLINE_CORPUS)
    assert off["status"] == "PASS", off
    assert int(off["case_count"]) >= 16, off
    assert off["metrics"]["precision"] == 1.0 and off["metrics"]["recall"] == 1.0, off

    # 2. Passive scorecard pin determinism + seeded telemetry
    pin1, files1 = compute_asset_pin_sha256(REPO_ROOT)
    pin2, _ = compute_asset_pin_sha256(REPO_ROOT)
    assert len(pin1) == 64 and pin1 == pin2 and "bin/checker-prompt.md" in files1

    td = tempfile.mkdtemp(prefix="sm-eval-selfcheck-")
    try:
        repo = os.path.join(td, "repo")
        os.makedirs(repo, exist_ok=True)
        subprocess.run(["git", "-C", repo, "init", "-q", "-b", "main"], check=True)
        rev_dir = pathlib.Path(repo) / "audit" / "reviews"
        rev_dir.mkdir(parents=True, exist_ok=True)
        (rev_dir / "T-1--demo.json").write_text(
            json.dumps({
                "task_id": "demo",
                "verdict": "pass",
                "review_rounds": [
                    {"number": 1, "verdict": "fail", "findings": ["a.py:1 bug", "b.py:2 fp"], "diagnostic": "refuted by guard at b.py:2"},
                    {"number": 2, "verdict": "pass", "findings": [], "diagnostic": ""},
                ],
            }),
            encoding="utf-8",
        )
        gk = _load_sibling("gate-kernel")
        prev_role = os.environ.get("SM_AGENT_ROLE")
        os.environ["SM_AGENT_ROLE"] = "supervisor"
        try:
            gk.set_freeze(repo, "demo", "a" * 40)
            gk.reopen_freeze(repo, "demo", "post-lgtm regression found")
        finally:
            if prev_role is None:
                os.environ.pop("SM_AGENT_ROLE", None)
            else:
                os.environ["SM_AGENT_ROLE"] = prev_role
        sc = build_passive_scorecard(repo, REPO_ROOT)
        tel = sc["telemetry"]
        assert tel["reviewed_tasks"] == 1 and tel["avg_rounds_to_pass"] == 2.0, tel
        assert tel["confirmed_findings_total"] == 1 and tel["contested_or_refuted_total"] == 1, tel
        assert tel["historical_precision"] == 0.5 and tel["post_lgtm_escape_rate"] == 1.0, tel

        # 3. Live mode fail-honest exit 3 when provider is cut off (403 AccessDeniedException)
        shim = os.path.join(td, "shim")
        os.makedirs(shim, exist_ok=True)
        fake_claude = os.path.join(shim, "claude")
        pathlib.Path(fake_claude).write_text(
            "#!/usr/bin/env bash\necho 'AccessDeniedException: bedrock-access-cutoff 403' >&2\nexit 1\n",
            encoding="utf-8",
        )
        os.chmod(fake_claude, 0o755)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{shim}:{old_path}"
        try:
            rc_cut, rep_cut = run_live_canary(DEFAULT_LIVE_CANARY, harness="claude", maker_model="gemini-2.5-pro", checker_model="claude-sonnet-4-6", timeout_sec=10)
            assert rc_cut == 3 and rep_cut["status"] == "PROVIDER_UNAVAILABLE", (rc_cut, rep_cut)

            # 4. R1 conflict rejected fail-closed with exit 2
            rc_r1, rep_r1 = run_live_canary(DEFAULT_LIVE_CANARY, harness="claude", maker_model="claude-opus-4-6", checker_model="claude-sonnet-4-6", timeout_sec=10)
            assert rc_r1 == 2 and rep_r1["status"] == "R1_CONFLICT", (rc_r1, rep_r1)
        finally:
            os.environ["PATH"] = old_path
    finally:
        shutil.rmtree(td, ignore_errors=True)

    print("OK")
    return 0


def main(argv: List[str]) -> int:
    if argv and argv[0] in ("selfcheck", "--selfcheck"):
        return _selfcheck()

    # Support `eval-bench.py scorecard ...` subcommand alongside `--offline` / `--live` flags
    mode_sub = ""
    rest = list(argv)
    if rest and rest[0] == "scorecard":
        mode_sub = "scorecard"
        rest = rest[1:]

    ap = argparse.ArgumentParser(prog="eval-bench.py", description="3-tier behavioral eval & benchmark harness")
    ap.add_argument("--selfcheck", action="store_true")
    ap.add_argument("--offline", action="store_true", help="run $0 deterministic offline evaluation (<5s)")
    ap.add_argument("--live", action="store_true", help="run live cross-model canary benchmark")
    ap.add_argument("--scorecard", action="store_true", help="compute $0 passive telemetry scorecard")
    ap.add_argument("--corpus", default=str(DEFAULT_OFFLINE_CORPUS))
    ap.add_argument("--canary", default=str(DEFAULT_LIVE_CANARY))
    ap.add_argument("--repo", default=".")
    ap.add_argument("--harness", choices=("auto", "pi", "claude"), default="auto")
    ap.add_argument("--maker-model", default=os.environ.get("SM_MAKER_MODEL", "gemini-2.5-pro"))
    ap.add_argument("--checker-model", default="")
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out-md", default="")
    args = ap.parse_args(rest)

    if args.selfcheck:
        return _selfcheck()

    if mode_sub == "scorecard" or args.scorecard:
        sc = build_passive_scorecard(args.repo, REPO_ROOT)
        md = render_scorecard_markdown(sc)
        if args.out_md:
            pathlib.Path(args.out_md).write_text(md, encoding="utf-8")
        print(json.dumps(sc, indent=2, sort_keys=True) if args.json else md, end="" if not args.json else "\n")
        return 0

    if args.live:
        rc, rep = run_live_canary(
            canary_path=pathlib.Path(args.canary),
            harness=args.harness,
            maker_model=args.maker_model,
            checker_model=args.checker_model,
            timeout_sec=args.timeout,
        )
        md = render_live_markdown(rep)
        if args.out_md:
            pathlib.Path(args.out_md).write_text(md, encoding="utf-8")
        print(json.dumps(rep, indent=2, sort_keys=True) if args.json else md, end="" if not args.json else "\n")
        return rc

    # Default or explicit --offline
    off = run_offline_eval(pathlib.Path(args.corpus))
    md = render_offline_markdown(off)
    if args.out_md:
        pathlib.Path(args.out_md).write_text(md, encoding="utf-8")
    print(json.dumps(off, indent=2, sort_keys=True) if args.json else md, end="" if not args.json else "\n")
    return 0 if off["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
