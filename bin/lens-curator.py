#!/usr/bin/env python3
"""lens-curator.py -- read-only precision and coverage curation report over checker lenses.

Usage: bin/lens-curator.py --report [--repo DIR] [--pr-state FILE]... [--json]
       bin/lens-curator.py --selfcheck
       bin/lens-curator.py --help

A HUMAN OWNS EVERY LENS EDIT/RETIREMENT DECISION. Strictly read-only on real data:
never writes, deletes, or locks any real file.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import importlib.util
import json
import os
import pathlib
import re
import stat
import subprocess
import tempfile
from collections import Counter
from typing import Dict, Iterable, List, Optional, Set, Tuple

EXIT_CANNOT_RUN = 1

NOISY_MIN_JUDGED = 3         # noise > confirmed AND (confirmed + noise) >= 3
WATCH_MIN_UNJUDGED_RUNS = 5  # (confirmed + noise) == 0 AND runs >= 5
WATCH_MIN_NOT_NAMING = 10    # runs == 0 AND (total_runs - runs) >= 10
WATCH_MIN_MISSING = 2        # missing >= 2

VERDICT_NOISY = "noisy-candidate"
VERDICT_WATCH = "watch"
VERDICT_KEEP = "keep"

REPORT_HEADER = "\t".join(["lens_id", "role", "runs", "confirmed", "noise", "missing", "precision", "verdict"])
_EXPLICIT_LENS_TAG_RE = re.compile(r"\[lens:([a-z0-9_-]+/[a-z0-9_-]+)\]", re.I)
_BARE_BRACKET_LENS_RE = re.compile(r"\[([a-z0-9_-]+/[a-z0-9_-]+)\]", re.I)


def _strict_json_loads(text: str):
    def _bad_const(val: str):
        raise ValueError(f"non-standard JSON constant {val!r}")
    return json.loads(text, parse_constant=_bad_const)


def _warn(msg: str) -> None:
    print(f"WARNING: {msg}", file=sys.stderr)


def _fatal(msg: str) -> None:
    sys.stderr.write(f"lens-curator.py: FATAL: {msg}\n")
    sys.exit(EXIT_CANNOT_RUN)


def _import_sibling(mod_name: str, filename: str):
    src = pathlib.Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(mod_name, str(src))
    if spec is None or spec.loader is None:
        _fatal(f"could not set up import of {src}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        _fatal(f"could not import {src}: {exc!r}")
    return module


_TE = _import_sibling("team_events_for_lens_curator", "team-events.py")
_RA = _import_sibling("review_attestation_for_lens_curator", "review-attestation.py")


def _validate_team_mode() -> bool:
    v = os.environ.get("SM_TEAM_MODE")
    if v in (None, "", "0"):
        return False
    if v == "1":
        return True
    _fatal(f"invalid SM_TEAM_MODE={v!r}: expected unset, 0, or 1")
    return False


def _walk_onerror(err: OSError) -> None:
    raise err


def _lenses_dir() -> pathlib.Path:
    env_dir = os.environ.get("SM_LENSES_DIR")
    if env_dir:
        return pathlib.Path(env_dir)
    return pathlib.Path(__file__).resolve().parent / "lenses"


def _enumerate_lenses(lenses_dir: pathlib.Path) -> List[str]:
    p_str = str(lenses_dir)
    if not os.path.lexists(p_str):
        raise FileNotFoundError(f"lenses directory not found: {lenses_dir}")
    lst = os.lstat(p_str)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
        raise OSError(f"lenses path is not a regular directory: {lenses_dir}")
    root_resolved = lenses_dir.resolve()
    lens_ids: List[str] = []
    for dirpath, dirnames, filenames in os.walk(p_str, onerror=_walk_onerror):
        for dname in dirnames:
            cand_dir = os.path.join(dirpath, dname)
            if os.path.islink(cand_dir):
                raise OSError(f"symlinked lenses subdirectory refused: {cand_dir}")
        for fname in filenames:
            if not fname.endswith(".md") or fname == "ROUTER.md":
                continue
            cand = os.path.join(dirpath, fname)
            cst = os.lstat(cand)
            if stat.S_ISLNK(cst.st_mode):
                raise OSError(f"symlinked lens file refused: {cand}")
            if not stat.S_ISREG(cst.st_mode):
                continue
            rel = pathlib.Path(cand).resolve().relative_to(root_resolved)
            lens_ids.append(rel.with_suffix("").as_posix())
    lens_ids.sort()
    return lens_ids


def _read_regular_file_or_absent(path: pathlib.Path) -> Optional[str]:
    p_str = str(path)
    try:
        fd = os.open(p_str, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        if os.path.lexists(p_str):
            raise
        return None
    except OSError:
        raise
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise IsADirectoryError(f"expected regular file, got mode {oct(fst.st_mode)}: {path}")
        chunks: List[bytes] = []
        total = 0
        cap = 16 * 1024 * 1024
        while total <= cap:
            buf = os.read(fd, 65536)
            if not buf:
                break
            chunks.append(buf)
            total += len(buf)
        if total > cap:
            raise OSError(f"file exceeds 16 MiB cap: {path}")
        return b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        os.close(fd)


def _read_jsonl_records(path: pathlib.Path) -> List[Dict[str, object]]:
    text = _read_regular_file_or_absent(path)
    if text is None:
        return []
    rows: List[Dict[str, object]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = _strict_json_loads(line)
        except ValueError:
            _warn(f"{path}:{lineno}: invalid JSON -- row excluded from all counts")
            continue
        if not isinstance(rec, dict):
            _warn(f"{path}:{lineno}: expected JSON object -- row excluded from all counts")
            continue
        rows.append(rec)
    return rows


def _read_team_event_records(events_root: pathlib.Path, kind: str) -> List[Dict[str, object]]:
    er_str = str(events_root)
    if os.path.lexists(er_str):
        erst = os.lstat(er_str)
        if stat.S_ISLNK(erst.st_mode) or not stat.S_ISDIR(erst.st_mode):
            raise OSError(f"team events root is a symlink or non-directory: {events_root}")
    else:
        return []
    kdir = events_root / kind
    k_str = str(kdir)
    if not os.path.lexists(k_str):
        return []
    lst = os.lstat(k_str)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
        raise OSError(f"team events path is not a regular directory: {kdir}")
    rows: List[Dict[str, object]] = []
    seen_ids: Set[str] = set()
    for fname in sorted(os.listdir(k_str)):
        if not fname.endswith(".json"):
            continue
        fpath = kdir / fname
        text = _read_regular_file_or_absent(fpath)
        if text is None:
            continue
        try:
            rec = _strict_json_loads(text)
        except ValueError:
            _warn(f"{fpath}: invalid JSON event -- excluded from all counts")
            continue
        if not isinstance(rec, dict):
            _warn(f"{fpath}: event is not a JSON object -- excluded from all counts")
            continue
        stem = fname[:-5]
        eid = rec.get("event_id")
        ekind = rec.get("event_kind")
        if (eid is not None and eid != stem) or (ekind is not None and ekind != kind):
            _warn(f"{fpath}: mismatched event_id/event_kind metadata -- excluded from all counts")
            continue
        dedup_key = eid if (isinstance(eid, str) and eid) else stem
        if dedup_key in seen_ids:
            continue
        seen_ids.add(dedup_key)
        rows.append(rec)
    return rows


def _extract_tagged_lenses(finding_text: str, real_set: Set[str]) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()
    for m in _EXPLICIT_LENS_TAG_RE.finditer(finding_text or ""):
        lid = m.group(1).lower()
        if lid not in seen:
            seen.add(lid)
            found.append(lid)
    for m in _BARE_BRACKET_LENS_RE.finditer(finding_text or ""):
        lid = m.group(1).lower()
        if lid in real_set and lid not in seen:
            seen.add(lid)
            found.append(lid)
    return found


def _classify_lens(runs: int, confirmed: int, noise: int, missing: int, total_runs: int) -> str:
    judged = confirmed + noise
    not_naming = max(0, total_runs - runs)
    if noise > confirmed and judged >= NOISY_MIN_JUDGED:
        return VERDICT_NOISY
    if (judged == 0 and runs >= WATCH_MIN_UNJUDGED_RUNS) or (runs == 0 and not_naming >= WATCH_MIN_NOT_NAMING) or (missing >= WATCH_MIN_MISSING):
        return VERDICT_WATCH
    return VERDICT_KEEP


def collect_lens_curation(
    repo_dir: pathlib.Path,
    lenses_dir: pathlib.Path,
    pr_state_files: Optional[Iterable[pathlib.Path]] = None,
) -> Dict[str, object]:
    _validate_team_mode()
    if not repo_dir.is_dir():
        raise FileNotFoundError(f"repository directory not found: {repo_dir}")

    real_lenses = _enumerate_lenses(lenses_dir)
    real_set = set(real_lenses)

    audit_dir = pathlib.Path(os.environ.get("SM_AUDIT_DIR") or (repo_dir / "audit"))
    if os.path.lexists(str(audit_dir)):
        ast = os.lstat(str(audit_dir))
        if stat.S_ISLNK(ast.st_mode) or not stat.S_ISDIR(ast.st_mode):
            raise OSError(f"audit path is not a regular directory: {audit_dir}")

    events_dir = pathlib.Path(os.environ.get("SM_TEAM_EVENTS_DIR") or (audit_dir / "events"))
    cov_ledger = pathlib.Path(os.environ.get("SM_LENS_COVERAGE_LEDGER") or (audit_dir / "lens-coverage.jsonl"))
    metrics_ledger = pathlib.Path(os.environ.get("SM_METRICS_LEDGER") or (audit_dir / "metrics.jsonl"))

    runs_by_id: Counter = Counter()
    missing_by_id: Counter = Counter()
    confirmed_by_id: Counter = Counter()
    noise_by_id: Counter = Counter()
    orphan_refs: Counter = Counter()
    total_runs = 0
    unattributed_findings = 0

    def _note_lens(lid: str, bucket: Counter) -> None:
        if lid in real_set:
            bucket[lid] += 1
        else:
            orphan_refs[lid] += 1

    # 1. Fold lens-coverage ledger + team events
    cov_records = _read_jsonl_records(cov_ledger) + _read_team_event_records(events_dir, "lens-coverage")
    for rec in cov_records:
        cov = rec.get("covered")
        miss = rec.get("missing")
        if not isinstance(cov, list) or not isinstance(miss, list):
            _warn("lens-coverage record missing list 'covered'/'missing' -- excluded")
            continue
        total_runs += 1
        for lid in {x for x in cov if isinstance(x, str) and x.strip()}:
            _note_lens(lid, runs_by_id)
        for lid in {x for x in miss if isinstance(x, str) and x.strip()}:
            _note_lens(lid, missing_by_id)

    # 2. Fold metrics ledger + team events (optional confirmed_lenses / rejected_lenses)
    metrics_records = _read_jsonl_records(metrics_ledger) + _read_team_event_records(events_dir, "metrics")
    for rec in metrics_records:
        conf_l = rec.get("confirmed_lenses")
        rej_l = rec.get("rejected_lenses")
        if isinstance(conf_l, list):
            for lid in {x for x in conf_l if isinstance(x, str) and x.strip()}:
                _note_lens(lid, confirmed_by_id)
        if isinstance(rej_l, list):
            for lid in {x for x in rej_l if isinstance(x, str) and x.strip()}:
                _note_lens(lid, noise_by_id)

    # 3. Fold committed audit/reviews/*.json attestations
    att_runs_by_id: Counter = Counter()
    att_total_runs = 0
    reviews_dir = audit_dir / "reviews"
    if os.path.lexists(str(reviews_dir)):
        rst = os.lstat(str(reviews_dir))
        if stat.S_ISLNK(rst.st_mode) or not stat.S_ISDIR(rst.st_mode):
            raise OSError(f"audit/reviews is not a regular directory: {reviews_dir}")
        for fname in sorted(os.listdir(str(reviews_dir))):
            if not fname.endswith(".json"):
                continue
            rpath = reviews_dir / fname
            rtext = _read_regular_file_or_absent(rpath)
            if rtext is None:
                continue
            try:
                att = _strict_json_loads(rtext)
            except ValueError:
                _warn(f"{rpath}: invalid JSON attestation -- excluded")
                continue
            if not isinstance(att, dict) or _RA.validate(att):
                _warn(f"{rpath}: failed attestation schema validation -- excluded")
                continue
            rounds = att.get("review_rounds") or []
            final_passed = att.get("verdict") == "pass"
            for r_obj in rounds:
                if not isinstance(r_obj, dict):
                    continue
                lc = r_obj.get("lens_coverage")
                active = sorted(k for k, v in (lc or {}).items() if isinstance(k, str) and v is True) if isinstance(lc, dict) else []
                if active:
                    att_total_runs += 1
                    for lid in active:
                        if lid in real_set:
                            att_runs_by_id[lid] += 1
                        else:
                            orphan_refs[lid] += 1
                if r_obj.get("verdict") == "fail" and final_passed:
                    for ftext in r_obj.get("findings") or []:
                        if not isinstance(ftext, str):
                            continue
                        tagged = _extract_tagged_lenses(ftext, real_set)
                        if tagged:
                            for lid in tagged:
                                _note_lens(lid, confirmed_by_id)
                        elif len(active) == 1:
                            _note_lens(active[0], confirmed_by_id)
                        else:
                            unattributed_findings += 1

    # Reconcile run floor from attestations so mixed cov_ledger + reviews never yields runs < att_runs
    total_runs = max(total_runs, att_total_runs)
    for lid, cnt in att_runs_by_id.items():
        if runs_by_id[lid] < cnt:
            runs_by_id[lid] = cnt

    # 4. Fold optional --pr-state JSON files (single state or history array, deduped by repo+pr+version)
    seen_states: Set[Tuple[str, int, int]] = set()
    state_objs: List[Dict[str, object]] = []
    for pfile in pr_state_files or []:
        ptext = _read_regular_file_or_absent(pathlib.Path(pfile))
        if ptext is None:
            raise FileNotFoundError(f"--pr-state file not found: {pfile}")
        try:
            pdata = _strict_json_loads(ptext)
        except ValueError as exc:
            raise OSError(f"--pr-state {pfile} is not valid JSON: {exc}") from exc
        items = pdata if isinstance(pdata, list) else ([pdata] if isinstance(pdata, dict) else None)
        if items is None:
            raise OSError(f"--pr-state {pfile} must be a JSON object or array of state objects")
        for st in items:
            if not isinstance(st, dict):
                raise OSError(f"--pr-state {pfile}: every state entry must be a JSON object")
            raw_repo = st.get("repository", "")
            raw_pr = st.get("pr_number", 0)
            raw_ver = st.get("review_version", 0)
            if not isinstance(raw_repo, str):
                raise OSError(f"--pr-state {pfile}: 'repository' must be a string")
            if raw_pr is None:
                raw_pr = 0
            if raw_ver is None:
                raw_ver = 0
            if type(raw_pr) is not int or type(raw_ver) is not int or raw_pr < 0 or raw_ver < 0:
                raise OSError(f"--pr-state {pfile}: 'pr_number' and 'review_version' must be non-negative integers")
            for list_field in ("open_findings", "waived_findings", "waivers", "ungrounded_finding_ids", "resolved_finding_ids"):
                if list_field in st and st[list_field] is not None and not isinstance(st[list_field], list):
                    raise OSError(f"--pr-state {pfile}: {list_field!r} must be a list")
            key = (raw_repo, raw_pr, raw_ver)
            if key != ("", 0, 0):
                if key in seen_states:
                    continue
                seen_states.add(key)
            state_objs.append(st)

    # Track finding ID -> attributed lens(es) across sequential PR review versions
    fid_to_lenses: Dict[str, List[str]] = {}
    counted_resolved_fids: Set[str] = set()
    counted_noise_fids: Set[str] = set()

    state_objs.sort(key=lambda s: (str(s.get("repository", "")), int(s.get("pr_number") or 0), int(s.get("review_version") or 0)))
    for st in state_objs:
        lc = st.get("lens_coverage")
        active = sorted(k for k, v in (lc or {}).items() if isinstance(k, str) and v is True) if isinstance(lc, dict) else []
        if active:
            total_runs += 1
            for lid in active:
                _note_lens(lid, runs_by_id)

        ungrounded_set = {x for x in (st.get("ungrounded_finding_ids") or []) if isinstance(x, str)}
        waived_ids = {x.get("id") for x in (st.get("waived_findings") or []) if isinstance(x, dict) and isinstance(x.get("id"), str)}
        waived_ids |= {w.get("finding_id") for w in (st.get("waivers") or []) if isinstance(w, dict) and isinstance(w.get("finding_id"), str)}

        for bucket_name in ("open_findings", "waived_findings"):
            for fobj in st.get(bucket_name) or []:
                if not isinstance(fobj, dict):
                    continue
                fid = fobj.get("id")
                ftext = fobj.get("text", "")
                if not isinstance(fid, str) or not isinstance(ftext, str):
                    continue
                if fid not in fid_to_lenses:
                    tagged = _extract_tagged_lenses(ftext, real_set)
                    if tagged:
                        fid_to_lenses[fid] = tagged
                    elif len(active) == 1:
                        fid_to_lenses[fid] = [active[0]]
                    else:
                        fid_to_lenses[fid] = []

        for fid in waived_ids | ungrounded_set:
            if not isinstance(fid, str) or fid in counted_noise_fids:
                continue
            counted_noise_fids.add(fid)
            owners = fid_to_lenses.get(fid, [])
            if owners:
                for lid in owners:
                    _note_lens(lid, noise_by_id)
            elif fid in fid_to_lenses:
                unattributed_findings += 1

        for fid in st.get("resolved_finding_ids") or []:
            if not isinstance(fid, str) or fid in counted_resolved_fids or fid in counted_noise_fids:
                continue
            counted_resolved_fids.add(fid)
            owners = fid_to_lenses.get(fid, [])
            if owners:
                for lid in owners:
                    _note_lens(lid, confirmed_by_id)
            else:
                unattributed_findings += 1

    for lid, cnt in sorted(orphan_refs.items()):
        _warn(f"orphaned lens reference {lid!r} seen {cnt} time(s) -- no matching file under {lenses_dir}")

    entries: List[Dict[str, object]] = []
    for lid in real_lenses:
        role = lid.split("/", 1)[0] if "/" in lid else lid
        runs = runs_by_id.get(lid, 0)
        conf = confirmed_by_id.get(lid, 0)
        ns = noise_by_id.get(lid, 0)
        miss = missing_by_id.get(lid, 0)
        judged = conf + ns
        prec: Optional[float] = round(float(conf) / float(judged), 3) if judged > 0 else None
        verdict = _classify_lens(runs, conf, ns, miss, total_runs)
        entries.append(
            {
                "id": lid,
                "role": role,
                "runs": runs,
                "confirmed": conf,
                "noise": ns,
                "missing": miss,
                "precision": prec,
                "verdict": verdict,
            }
        )

    return {
        "schema_version": 1,
        "repo": str(repo_dir.resolve()),
        "total_runs": total_runs,
        "unattributed_findings": unattributed_findings,
        "lenses": entries,
    }


HELP_TEXT = """lens-curator.py -- read-only precision and coverage curation report over checker lenses.

Usage:
  bin/lens-curator.py --report [--repo DIR] [--pr-state FILE]... [--json]
  bin/lens-curator.py --selfcheck
  bin/lens-curator.py --help

A HUMAN OWNS EVERY LENS EDIT/RETIREMENT DECISION. This tool only proposes signal from
recorded audit and PR-review evidence; it never edits, deletes, disables, or rewrites any
lens file, and takes zero locks. --selfcheck is the sole explicit exception: it builds and
cleans up throwaway fixtures inside an isolated temp directory without touching real data.

--report prints a deterministic tab-separated table to stdout sorted by lens_id (or JSON
when --json is supplied):
  lens_id<TAB>role<TAB>runs<TAB>confirmed<TAB>noise<TAB>missing<TAB>precision<TAB>verdict

Verdict rules:
  noisy-candidate   noise > confirmed AND (confirmed + noise) >= 3
  watch             ((confirmed + noise) == 0 AND runs >= 5) OR
                    (runs == 0 AND (total_runs - runs) >= 10) OR
                    (missing >= 2)
  keep              otherwise (default)

Anti-contamination rule: findings from multi-lens rounds without an explicit [lens:<id>] tag
or metrics attribution are tallied in unattributed_findings rather than blamed on co-running
lenses. Exit status: 0 on success, 1 (EXIT_CANNOT_RUN) on bad usage or unreadable inputs.
"""


def _selfcheck() -> int:
    saved = {k: os.environ.get(k) for k in ("SM_TEAM_MODE", "SM_LENSES_DIR", "SM_AUDIT_DIR", "SM_LENS_COVERAGE_LEDGER", "SM_METRICS_LEDGER", "SM_TEAM_EVENTS_DIR")}
    os.environ["SM_TEAM_MODE"] = "0"
    for k in ("SM_LENSES_DIR", "SM_AUDIT_DIR", "SM_LENS_COVERAGE_LEDGER", "SM_METRICS_LEDGER", "SM_TEAM_EVENTS_DIR"):
        os.environ.pop(k, None)
    try:
        with tempfile.TemporaryDirectory(prefix="lens-curator-selfcheck-") as tmp:
            root = pathlib.Path(tmp)
            ldir = root / "lenses"
            (ldir / "qa").mkdir(parents=True)
            (ldir / "redteam").mkdir(parents=True)
            (ldir / "qa" / "ROUTER.md").write_text("# router\n", encoding="utf-8")
            (ldir / "qa" / "not-a-lens.md").mkdir()  # directory named *.md must be ignored
            for rel in ("qa/sharp", "qa/noisy", "qa/silent", "qa/unused", "redteam/flaky"):
                p = ldir / f"{rel}.md"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f"# {rel}\n", encoding="utf-8")

            repo = root / "repo"
            repo.mkdir()

            # 1. Fresh state (no audit/ directory at all) -> exit 0, all keep, 0 runs
            fresh = collect_lens_curation(repo, ldir)
            assert [e["id"] for e in fresh["lenses"]] == ["qa/noisy", "qa/sharp", "qa/silent", "qa/unused", "redteam/flaky"]
            assert all(e["verdict"] == "keep" and e["runs"] == 0 for e in fresh["lenses"])

            # 2. Populate coverage, metrics, and PR state history to hit every classification boundary
            adir = repo / "audit"
            adir.mkdir()
            cov_lines = []
            # 10 total runs: qa/sharp covered 4x, qa/noisy covered 4x, qa/silent covered 5x (0 judged -> watch),
            # redteam/flaky missing 2x (-> watch), qa/unused covered 0x across 10 runs (-> watch)
            for idx in range(10):
                cov = ["qa/sharp"] if idx < 4 else (["qa/noisy"] if idx < 8 else ["qa/silent"])
                if idx in (0, 1, 2, 3):
                    cov.append("qa/silent")
                miss = ["redteam/flaky"] if idx < 2 else []
                cov_lines.append(json.dumps({"timestamp": idx + 1, "requested": cov + miss, "covered": cov, "missing": miss, "verdict": "pass"}))
            cov_lines.append("{corrupt json line that must warn and be skipped")
            (adir / "lens-coverage.jsonl").write_text("\n".join(cov_lines) + "\n", encoding="utf-8")

            # Metrics: qa/sharp confirmed 3x, noise 0x -> keep (precision 1.0); qa/noisy confirmed 1x, noise 2x -> noisy-candidate
            m_lines = [
                json.dumps({"ts": "t1", "task": "a", "round": 1, "maker": "pi", "verdict": "fail", "tags": [], "lesson_ids": [], "confirmed_lenses": ["qa/sharp", "qa/noisy"]}),
                json.dumps({"ts": "t2", "task": "a", "round": 2, "maker": "pi", "verdict": "fail", "tags": [], "lesson_ids": [], "confirmed_lenses": ["qa/sharp"], "rejected_lenses": ["qa/noisy"]}),
                json.dumps({"ts": "t3", "task": "b", "round": 1, "maker": "pi", "verdict": "fail", "tags": [], "lesson_ids": [], "confirmed_lenses": ["qa/sharp"], "rejected_lenses": ["qa/noisy"]}),
            ]
            (adir / "metrics.jsonl").write_text("\n".join(m_lines) + "\n", encoding="utf-8")

            # PR state history: multi-lens untagged finding is unattributed (not smeared), while [lens:qa/sharp] resolved counts confirmed
            pr_hist = root / "pr-history.json"
            pr_hist.write_text(
                json.dumps([
                    {
                        "repository": "acme/widgets",
                        "pr_number": 7,
                        "review_version": 1,
                        "lens_coverage": {"qa/sharp": True, "qa/silent": True},
                        "open_findings": [
                            {"id": "F-aaaaaaaaaaaa", "text": "src/a.py:1 [lens:qa/sharp] real bug"},
                            {"id": "F-bbbbbbbbbbbb", "text": "src/b.py:2 untagged multi-lens finding"},
                        ],
                    },
                    {
                        "repository": "acme/widgets",
                        "pr_number": 7,
                        "review_version": 1,  # duplicate state entry must be deduped!
                        "lens_coverage": {"qa/sharp": True, "qa/silent": True},
                        "open_findings": [],
                    },
                    {
                        "repository": "acme/widgets",
                        "pr_number": 7,
                        "review_version": 2,
                        "lens_coverage": {"qa/sharp": True, "qa/silent": True},
                        "open_findings": [],
                        "waived_findings": [{"id": "F-bbbbbbbbbbbb", "text": "src/b.py:2 untagged multi-lens finding"}],
                        "resolved_finding_ids": ["F-aaaaaaaaaaaa"],
                    },
                ]),
                encoding="utf-8",
            )

            rep = collect_lens_curation(repo, ldir, [pr_hist])
            by_id = {e["id"]: e for e in rep["lenses"]}
            assert by_id["qa/sharp"]["verdict"] == "keep" and by_id["qa/sharp"]["confirmed"] == 4 and by_id["qa/sharp"]["precision"] == 1.0
            assert by_id["qa/noisy"]["verdict"] == "noisy-candidate" and by_id["qa/noisy"]["noise"] == 2 and by_id["qa/noisy"]["confirmed"] == 1
            assert by_id["qa/silent"]["verdict"] == "watch" and by_id["qa/silent"]["confirmed"] == 0 and by_id["qa/silent"]["noise"] == 0
            assert by_id["qa/unused"]["verdict"] == "watch" and by_id["qa/unused"]["runs"] == 0
            assert by_id["redteam/flaky"]["verdict"] == "watch" and by_id["redteam/flaky"]["missing"] == 2
            assert rep["unattributed_findings"] == 1

            # 3. Dangling symlink at ledger path -> fatal EXIT_CANNOT_RUN (1)
            dangling = root / "dangling-cov.jsonl"
            os.symlink(str(root / "nonexistent-target"), str(dangling))
            p_dang = subprocess.run(
                [sys.executable, "-B", __file__, "--report", "--repo", str(repo)],
                env={**os.environ, "SM_LENSES_DIR": str(ldir), "SM_LENS_COVERAGE_LEDGER": str(dangling)},
                capture_output=True,
                text=True,
            )
            assert p_dang.returncode == EXIT_CANNOT_RUN and p_dang.stdout == ""

            # 4. Invalid SM_TEAM_MODE and conflicting flags -> fatal EXIT_CANNOT_RUN (1)
            p_tm = subprocess.run(
                [sys.executable, "-B", __file__, "--report", "--repo", str(repo)],
                env={**os.environ, "SM_LENSES_DIR": str(ldir), "SM_TEAM_MODE": "typo"},
                capture_output=True,
                text=True,
            )
            assert p_tm.returncode == EXIT_CANNOT_RUN
            p_both = subprocess.run(
                [sys.executable, "-B", __file__, "--report", "--selfcheck"],
                capture_output=True,
                text=True,
            )
            assert p_both.returncode == EXIT_CANNOT_RUN

        print("OK (lens-curator selfcheck)")
        return 0
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def main(argv: Optional[List[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        _fatal("expected one of --report, --selfcheck, or --help")
    if raw in (["-h"], ["--help"]):
        print(HELP_TEXT, end="")
        return 0
    if raw in (["selfcheck"], ["--selfcheck"]):
        return _selfcheck()

    report_mode = False
    json_mode = False
    repo_arg = "."
    pr_states: List[pathlib.Path] = []
    i = 0
    while i < len(raw):
        arg = raw[i]
        if arg == "--report":
            report_mode = True
            i += 1
        elif arg == "--json":
            json_mode = True
            i += 1
        elif arg == "--repo" and i + 1 < len(raw):
            repo_arg = raw[i + 1]
            i += 2
        elif arg == "--pr-state" and i + 1 < len(raw):
            pr_states.append(pathlib.Path(raw[i + 1]))
            i += 2
        elif arg in ("--selfcheck", "selfcheck", "-h", "--help"):
            _fatal(f"{arg} cannot be combined with other flags")
        else:
            _fatal(f"unknown or incomplete argument: {arg!r}")

    if not report_mode:
        _fatal("missing --report (see --help)")

    try:
        data = collect_lens_curation(pathlib.Path(repo_arg), _lenses_dir(), pr_states)
    except (OSError, ValueError, TypeError) as exc:
        _fatal(f"cannot run at all: {exc}")

    if json_mode:
        print(json.dumps(data, indent=2))
    else:
        print(REPORT_HEADER)
        for e in data["lenses"]:  # type: ignore[index]
            prec_s = f"{e['precision']:.3f}" if e["precision"] is not None else "n/a"
            print(
                "\t".join(
                    [
                        str(e["id"]),
                        str(e["role"]),
                        str(e["runs"]),
                        str(e["confirmed"]),
                        str(e["noise"]),
                        str(e["missing"]),
                        prec_s,
                        str(e["verdict"]),
                    ]
                )
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
