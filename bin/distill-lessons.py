#!/usr/bin/env python3
"""distill-lessons.py -- read-only recurring defect miner & lesson draft generator.

Scans `audit/reviews/*.json` and `audit/decision/*.md` (plus legacy
`audit/decision.md`), clusters recurring confirmed defect patterns across
distinct tasks/reviews, drafts `lesson-lookup.py mint`-validated candidate
lessons into a staging directory (NEVER writing to `bin/lessons/` or invoking
`mint` autonomously), and flags syntactically checkable patterns for static
lint / Semgrep promotion (`V1036.003`).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import importlib.util
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_LESSONS_DIR = SCRIPT_DIR / "lessons"
MAX_SCAN_FILE_BYTES = 2 * 1024 * 1024

# Curated recurring defect archetypes with guaranteed `lesson-lookup.py mint`-compliant
# single-sentence imperative bodies and `V1036.003` lint-promotion metadata.
PATTERN_CATALOG: List[Dict[str, Any]] = [
    {
        "slug": "confinement-symlink-nofollow",
        "category": "debugging",
        "tags": ["security", "symlink", "filesystem", "confinement"],
        "match_re": re.compile(r"\b(symlink|o_nofollow|lstat|path[- ]traversal|zip[- ]slip)\b", re.IGNORECASE),
        "body": (
            "Verify every untrusted or workspace-relative file access with lstat and O_NOFOLLOW across "
            "ancestor directories — symlink indirection can redirect reads, writes, or unlinks outside "
            "the intended root."
        ),
        "lint_promotion_candidate": True,
        "lint_rule_hint": "Flag open()/Path.read_text()/unlink() on workspace paths lacking prior lstat/O_NOFOLLOW checks.",
    },
    {
        "slug": "subprocess-argv-no-shell",
        "category": "debugging",
        "tags": ["security", "subprocess", "injection", "git"],
        "match_re": re.compile(r"\b(shell\s*=\s*true|command[- ]injection|option[- ]injection|--no-ext-diff|hooksPath)\b", re.IGNORECASE),
        "body": (
            "Run external commands and git invocations as explicit argument lists with shell disabled, "
            "hooks disabled, and '--' before positional paths — untrusted refs or filenames must not be "
            "interpreted as shell syntax or CLI flags."
        ),
        "lint_promotion_candidate": True,
        "lint_rule_hint": "Semgrep rule forbidding subprocess.*(..., shell=True) and git diff/log calls without '--' path termination.",
    },
    {
        "slug": "concurrency-fold-inside-lock",
        "category": "debugging",
        "tags": ["concurrency", "locking", "toctou", "atomicity"],
        "match_re": re.compile(r"\b(toctou|check-then-act|race[- ]condition|flock|atomic[- ]write|os\.replace)\b", re.IGNORECASE),
        "body": (
            "Always re-read state inside the exclusive lock and persist updates via same-directory temporary "
            "files with atomic replace — unlocked pre-checks and in-place writes corrupt state under concurrent callers."
        ),
        "lint_promotion_candidate": False,
        "lint_rule_hint": "",
    },
    {
        "slug": "subprocess-timeout-process-group",
        "category": "debugging",
        "tags": ["subprocess", "timeout", "cleanup", "reliability"],
        "match_re": re.compile(r"\b(killpg|start_new_session|orphan[- ]process|zombie|pipe[- ]deadlock|timeoutexpired)\b", re.IGNORECASE),
        "body": (
            "Run bounded child commands in a dedicated session and terminate the entire process group on "
            "timeout — killing only the parent wrapper leaves grandchild processes holding locks or pipes open."
        ),
        "lint_promotion_candidate": True,
        "lint_rule_hint": "Flag subprocess.Popen/run with timeout lacking start_new_session=True or temp-file output capture.",
    },
    {
        "slug": "strict-json-and-bool-int-guards",
        "category": "debugging",
        "tags": ["validation", "json", "types", "python"],
        "match_re": re.compile(r"\b(parse_constant|\bnan\b|infinity|isinstance\([^)]*int\)|bool[- ]is[- ]int)\b", re.IGNORECASE),
        "body": (
            "Reject non-standard JSON NaN or Infinity constants via parse_constant and check exact integer "
            "type before accepting numeric bounds — Python treats booleans as integers and json accepts NaN "
            "by default."
        ),
        "lint_promotion_candidate": True,
        "lint_rule_hint": "Semgrep rule flagging json.loads() without parse_constant and isinstance(x, int) without not isinstance(x, bool) in schema validators.",
    },
    {
        "slug": "vacuous-or-tautological-tests",
        "category": "testing",
        "tags": ["testing", "verification", "regression", "mutants"],
        "match_re": re.compile(r"\b(vacuous|tautolog|formula[- ]repetition|always[- ]green|pytest\.skip|xfail)\b", re.IGNORECASE),
        "body": (
            "Assert concrete expected literals against real behavior and verify the test fails when the "
            "production fix is reverted — recomputing the production formula or skipping assertions masks "
            "broken code."
        ),
        "lint_promotion_candidate": True,
        "lint_rule_hint": "Flag pytest.skip/unittest.skip in contract tests and assertions comparing f(x) to an identical inline expression.",
    },
    {
        "slug": "untrusted-input-nonce-fencing",
        "category": "workflow",
        "tags": ["prompts", "security", "injection", "delimiters"],
        "match_re": re.compile(r"\b(prompt[- ]injection|untrusted[- ](?:data|input|diff|spec)|nonce[- ]fence|closing[- ]tag)\b", re.IGNORECASE),
        "body": (
            "Always wrap untrusted diffs, specs, and external comments inside per-run nonce-tagged delimiters "
            "after scrubbing matching tag names — static fences allow embedded text to close the block and spoof "
            "instructions."
        ),
        "lint_promotion_candidate": True,
        "lint_rule_hint": "Check prompt builders for static XML/markdown fences around raw git diff or ticket text.",
    },
]

STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "where", "which",
    "missing", "issue", "bug", "error", "file", "line", "code", "should", "must", "could",
    "would", "have", "has", "been", "were", "was", "not", "are", "can", "may", "also", "only",
})
TOKEN_RE = re.compile(r"[a-z][a-z0-9_-]{3,30}")
TASK_ID_CLEAN_RE = re.compile(r"[^A-Za-z0-9_-]+")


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


def _safe_read_regular(path: pathlib.Path, root_bound: pathlib.Path) -> Optional[str]:
    try:
        rel = path.relative_to(root_bound)
    except ValueError:
        return None
    cur = root_bound
    for part in rel.parts[:-1]:
        cur = cur / part
        try:
            st_d = os.lstat(str(cur))
        except OSError:
            return None
        if stat.S_ISLNK(st_d.st_mode) or not stat.S_ISDIR(st_d.st_mode):
            return None
    target = cur / rel.parts[-1]
    try:
        st = os.lstat(str(target))
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SCAN_FILE_BYTES:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(target), flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_SCAN_FILE_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_SCAN_FILE_BYTES or b"\x00" in raw:
        return None
    return raw.decode("utf-8", "replace")


def _load_lesson_lookup_module() -> Any:
    ll_path = SCRIPT_DIR / "lesson-lookup.py"
    spec = importlib.util.spec_from_file_location("sm_lesson_lookup", str(ll_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {ll_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sanitize_task_id(raw: str) -> str:
    cleaned = TASK_ID_CLEAN_RE.sub("-", (raw or "").strip()).strip("-")
    if not cleaned:
        return "audit-mined"
    return cleaned[:96]


def _collect_observations(repo: pathlib.Path) -> List[Dict[str, str]]:
    """Collect confirmed finding/decision records as `{source_id, task_id, text}`."""
    obs: List[Dict[str, str]] = []

    reviews_dir = repo / "audit" / "reviews"
    if reviews_dir.exists() and not reviews_dir.is_symlink() and reviews_dir.is_dir():
        for jf in sorted(reviews_dir.glob("*.json")):
            raw = _safe_read_regular(jf, repo)
            if not raw:
                continue
            try:
                doc = _strict_json_loads(raw)
            except ValueError:
                continue
            if not isinstance(doc, dict):
                continue
            task_id = _sanitize_task_id(str(doc.get("task_id") or doc.get("jira") or jf.stem))
            findings = doc.get("findings")
            if isinstance(findings, list):
                for idx, item in enumerate(findings):
                    if isinstance(item, dict):
                        conf = str(item.get("confidence", "CONFIRMED")).upper()
                        if conf != "CONFIRMED":
                            continue
                        txt = " ".join(
                            str(item.get(k, ""))
                            for k in ("summary", "title", "message", "detail", "category", "lens")
                            if item.get(k)
                        ).strip()
                        if txt:
                            obs.append({"source_id": f"{jf.name}#{idx}", "task_id": task_id, "text": txt})
                    elif isinstance(item, str) and item.strip():
                        obs.append({"source_id": f"{jf.name}#{idx}", "task_id": task_id, "text": item.strip()})
            # Also check pr-review-state style history or open_findings if stored in JSON
            open_f = doc.get("open_findings")
            if isinstance(open_f, dict):
                for fid, fobj in sorted(open_f.items()):
                    if isinstance(fobj, dict):
                        txt = str(fobj.get("summary") or fobj.get("message") or "").strip()
                        if txt:
                            obs.append({"source_id": f"{jf.name}:{fid}", "task_id": task_id, "text": txt})

    dec_dir = repo / "audit" / "decision"
    if dec_dir.exists() and not dec_dir.is_symlink() and dec_dir.is_dir():
        for mf in sorted(dec_dir.glob("*.md")):
            raw = _safe_read_regular(mf, repo)
            if not raw:
                continue
            stem_parts = mf.stem.split("--", 1)
            task_id = _sanitize_task_id(stem_parts[1] if len(stem_parts) == 2 else mf.stem)
            obs.append({"source_id": f"decision/{mf.name}", "task_id": task_id, "text": raw[:8192]})

    legacy_dec = repo / "audit" / "decision.md"
    if legacy_dec.exists() and not legacy_dec.is_symlink():
        raw = _safe_read_regular(legacy_dec, repo)
        if raw:
            for idx, chunk in enumerate(re.split(r"\n(?=##\s+)", raw)):
                if chunk.strip():
                    obs.append({"source_id": f"decision.md#{idx}", "task_id": f"decision-{idx}", "text": chunk[:4096]})

    return obs


def _render_mint_compatible_draft(
    category: str,
    tags: Sequence[str],
    evidence: str,
    earned_in: str,
    body: str,
) -> str:
    clean_tags = [re.sub(r"[^a-z0-9-]+", "-", t.lower()).strip("-") for t in tags]
    clean_tags = [t for t in clean_tags if t][:5] or ["verification"]
    tag_lines = "\n".join(f"  - {t}" for t in clean_tags)
    clean_earned = _sanitize_task_id(earned_in)
    clean_body = re.sub(r"\s+", " ", body.strip())
    return (
        "---\n"
        f"category: {category}\n"
        "tags:\n"
        f"{tag_lines}\n"
        f"evidence: {evidence}\n"
        f"earned-in: {clean_earned}\n"
        "helpful_count: 0\n"
        "harmful_count: 0\n"
        "---\n"
        f"{clean_body}\n"
    )


def _validate_draft_against_mint_rules(ll_mod: Any, draft_text: str, slug: str, category: str, valid_categories: Set[str]) -> None:
    if category not in valid_categories:
        raise ValueError(f"draft category {category!r} not in existing lessons categories {sorted(valid_categories)}")
    if not ll_mod._LESSON_ID_RE.match(slug):
        raise ValueError(f"draft slug {slug!r} failed _LESSON_ID_RE")
    fm, body = ll_mod.parse_frontmatter(draft_text)
    if not fm:
        raise ValueError("draft frontmatter failed parse_frontmatter")
    end_idx = draft_text.find("\n---\n", 4)
    raw_fm = draft_text[4:end_idx]
    if not ll_mod._mint_tags_written_as_list(raw_fm):
        raise ValueError("draft tags failed _mint_tags_written_as_list")
    if not ll_mod._TASK_ID_RE.match(str(fm.get("earned-in", ""))):
        raise ValueError(f"draft earned-in {fm.get('earned-in')!r} failed _TASK_ID_RE")
    if str(fm.get("evidence", "")).upper() == "E4":
        raise ValueError("draft must never claim reserved E4 evidence")
    if not ll_mod._is_single_sentence_body(body):
        raise ValueError(f"draft body failed _is_single_sentence_body: {body!r}")


OS_ROOT_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})


def _walk_components_rejecting_symlinks(abs_path: str, flag_label: str) -> Tuple[str, List[str]]:
    """Walk `abs_path` from `/` downward via `os.lstat`: allow only depth-1 OS root symlinks
    (`/tmp`, `/var`, `/etc` -> `/private/...`), rejecting ANY other symlink anywhere in the path."""
    parts = pathlib.Path(abs_path).parts
    cur = parts[0]
    missing_tail: List[str] = []
    in_missing = False
    for idx, seg in enumerate(parts[1:], start=1):
        if in_missing:
            missing_tail.append(seg)
            continue
        cand = os.path.join(cur, seg)
        try:
            st = os.lstat(cand)
        except FileNotFoundError:
            in_missing = True
            missing_tail.append(seg)
            continue
        if stat.S_ISLNK(st.st_mode):
            if idx == 1 and cand.casefold() in OS_ROOT_SYMLINKS and os.path.isdir(cand):
                cur = os.path.realpath(cand)
                continue
            raise ValueError(f"{flag_label} must not be or traverse a symlink: {cand}")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"{flag_label} component is not a directory: {cand}")
        cur = cand
    return os.path.realpath(cur), missing_tail


def _validate_staging_out_dir(out_dir_arg: str, repo: pathlib.Path, lessons_dir: pathlib.Path) -> pathlib.Path:
    if not out_dir_arg or "\x00" in out_dir_arg:
        raise ValueError("invalid --out-dir")
    p_raw = pathlib.Path(out_dir_arg)
    if not p_raw.is_absolute():
        p_abs = os.path.normpath(os.path.join(str(repo), out_dir_arg))
    else:
        p_abs = os.path.normpath(out_dir_arg)

    resolved_anc, missing_tail = _walk_components_rejecting_symlinks(p_abs, "--out-dir")
    resolved_full = os.path.normpath(os.path.join(resolved_anc, *missing_tail)) if missing_tail else resolved_anc
    resolved = pathlib.Path(resolved_full)

    # 3. Proposal-first guardrail: NEVER allow writing directly into live lessons store
    #    (handles case-insensitive APFS `BIN/LESSONS` and `SM_LESSONS_DIR`!).
    protected_roots: List[str] = [
        os.path.realpath(str(lessons_dir)),
        os.path.realpath(str(repo / "bin" / "lessons")),
    ]
    env_lessons = os.environ.get("SM_LESSONS_DIR", "").strip()
    if env_lessons:
        protected_roots.append(os.path.realpath(env_lessons))

    res_cf = resolved_full.casefold()
    sep_cf = os.sep.casefold()
    for prot in protected_roots:
        prot_cf = prot.casefold()
        if res_cf == prot_cf or res_cf.startswith(prot_cf + sep_cf):
            raise ValueError(
                f"refusing --out-dir inside live lessons store ({prot}); "
                f"stage candidates elsewhere and adopt after human review via lesson-lookup.py mint"
            )
        if os.path.exists(prot) and os.path.exists(resolved_full):
            try:
                if os.path.samefile(prot, resolved_full):
                    raise ValueError(f"refusing --out-dir aliasing live lessons store ({prot})")
            except OSError:
                pass
    return resolved


def _atomic_write_staging(path: pathlib.Path, content: str) -> None:
    parent = path.parent
    if os.path.islink(str(parent)) or os.path.islink(str(path)):
        raise ValueError(f"refusing symlinked staging path: {path}")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parent.is_symlink() or path.is_symlink():
        raise ValueError(f"refusing symlinked staging path: {path}")
    fd, tmp = tempfile.mkstemp(dir=str(parent), prefix=".draft.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def distill_lessons(
    repo: pathlib.Path,
    min_occurrences: int = 2,
    propose: bool = False,
    out_dir: Optional[str] = None,
    lessons_dir: pathlib.Path = DEFAULT_LESSONS_DIR,
) -> Dict[str, Any]:
    if type(min_occurrences) is not int or min_occurrences < 1 or min_occurrences > 1000:
        raise ValueError("--min-occurrences must be an integer in 1..1000")

    ll_mod = _load_lesson_lookup_module()
    valid_cats = set(ll_mod._discover_categories(str(lessons_dir))) or {"debugging", "testing", "workflow"}
    existing_slugs: Set[str] = set()
    if lessons_dir.is_dir():
        for md in lessons_dir.rglob("*.md"):
            existing_slugs.add(md.stem)

    observations = _collect_observations(repo)
    matched_obs_indices: Set[int] = set()
    candidates: List[Dict[str, Any]] = []

    for pat in PATTERN_CATALOG:
        hits: List[Dict[str, str]] = []
        for idx, ob in enumerate(observations):
            if pat["match_re"].search(ob["text"]):
                hits.append(ob)
                matched_obs_indices.add(idx)
        distinct_sources = sorted({h["source_id"] for h in hits})
        if len(distinct_sources) < min_occurrences:
            continue
        cat = pat["category"] if pat["category"] in valid_cats else sorted(valid_cats)[0]
        base_slug = pat["slug"]
        slug = base_slug
        if slug in existing_slugs:
            slug = f"{base_slug}-mined"
            suffix_n = 2
            while slug in existing_slugs:
                slug = f"{base_slug}-mined-{suffix_n}"
                suffix_n += 1
        earned_in = hits[-1]["task_id"]
        evidence = "E2" if len(distinct_sources) >= 3 else "E1"
        draft_md = _render_mint_compatible_draft(cat, pat["tags"], evidence, earned_in, pat["body"])
        _validate_draft_against_mint_rules(ll_mod, draft_md, slug, cat, valid_cats)
        candidates.append({
            "slug": slug,
            "category": cat,
            "occurrences": len(distinct_sources),
            "sources": distinct_sources[:10],
            "earned_in": earned_in,
            "evidence": evidence,
            "tags": list(pat["tags"]),
            "body": pat["body"],
            "lint_promotion_candidate": bool(pat["lint_promotion_candidate"]),
            "lint_rule_hint": pat["lint_rule_hint"],
            "draft_markdown": draft_md,
            "staged_path": None,
        })

    # Fallback lexical clusterer for novel domain-specific recurring terms
    unmatched_by_term: Dict[str, List[Dict[str, str]]] = {}
    for idx, ob in enumerate(observations):
        if idx in matched_obs_indices:
            continue
        toks = {
            t for t in TOKEN_RE.findall(ob["text"].lower())
            if t not in STOPWORDS and not t.isdigit()
        }
        for t in toks:
            unmatched_by_term.setdefault(t, []).append(ob)

    for term, term_hits in sorted(unmatched_by_term.items(), key=lambda kv: (-len({x["source_id"] for x in kv[1]}), kv[0])):
        sources = sorted({h["source_id"] for h in term_hits})
        if len(sources) < max(min_occurrences, 3):
            continue
        clean_term = re.sub(r"[^a-z0-9-]+", "-", term).strip("-")
        if len(clean_term) < 4:
            continue
        slug = f"verify-{clean_term}-invariant"[:60].strip("-")
        if slug in existing_slugs or any(c["slug"] == slug for c in candidates):
            continue
        cat = "debugging" if "debugging" in valid_cats else sorted(valid_cats)[0]
        earned_in = term_hits[-1]["task_id"]
        body = (
            f"Verify {clean_term.replace('-', ' ')} invariants across boundary inputs and regression tests — "
            f"recurring audit findings flagged repeated regressions on this surface."
        )
        draft_md = _render_mint_compatible_draft(cat, [clean_term, "audit", "regression"], "E1", earned_in, body)
        _validate_draft_against_mint_rules(ll_mod, draft_md, slug, cat, valid_cats)
        candidates.append({
            "slug": slug,
            "category": cat,
            "occurrences": len(sources),
            "sources": sources[:10],
            "earned_in": earned_in,
            "evidence": "E1",
            "tags": [clean_term, "audit", "regression"],
            "body": body,
            "lint_promotion_candidate": False,
            "lint_rule_hint": "",
            "draft_markdown": draft_md,
            "staged_path": None,
        })
        if len(candidates) >= 12:
            break

    candidates.sort(key=lambda c: (-c["occurrences"], c["category"], c["slug"]))

    staged_dir_str: Optional[str] = None
    if propose or out_dir is not None:
        target_out = _validate_staging_out_dir(out_dir or ".secondmate/lesson-drafts", repo, lessons_dir)
        staged_dir_str = str(target_out)
        for cand in candidates:
            dst = target_out / cand["category"] / f"{cand['slug']}.md"
            _atomic_write_staging(dst, cand["draft_markdown"])
            cand["staged_path"] = str(dst)

    return {
        "scanned_observations": len(observations),
        "min_occurrences": min_occurrences,
        "candidate_count": len(candidates),
        "lint_promotion_count": sum(1 for c in candidates if c["lint_promotion_candidate"]),
        "staged_dir": staged_dir_str,
        "human_review_required": True,
        "mint_command_hint": "bin/lesson-lookup.py mint --file <staged_path>",
        "candidates": candidates,
    }


def _run_selfcheck() -> int:
    # Validate EVERY entry in PATTERN_CATALOG against lesson-lookup.py mint rules unconditionally!
    ll_mod = _load_lesson_lookup_module()
    valid_cats = set(ll_mod._discover_categories(str(DEFAULT_LESSONS_DIR))) or {"debugging", "testing", "workflow"}
    for pat in PATTERN_CATALOG:
        cat = pat["category"] if pat["category"] in valid_cats else sorted(valid_cats)[0]
        draft_md = _render_mint_compatible_draft(cat, pat["tags"], "E1", "selfcheck-task", pat["body"])
        _validate_draft_against_mint_rules(ll_mod, draft_md, pat["slug"], cat, valid_cats)

    tmp = tempfile.mkdtemp(prefix="sm-distill-lessons-")
    try:
        repo = pathlib.Path(tmp) / "repo"
        repo.mkdir(mode=0o700)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_TERMINAL_PROMPT"] = "0"
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, env=env)

        rev_dir = repo / "audit" / "reviews"
        dec_dir = repo / "audit" / "decision"
        rev_dir.mkdir(parents=True)
        dec_dir.mkdir(parents=True)

        (rev_dir / "r1.json").write_text(
            json.dumps({
                "task_id": "task-alpha",
                "findings": [
                    {"confidence": "CONFIRMED", "summary": "Path traversal via symlink without O_NOFOLLOW or lstat."},
                    {"confidence": "CONFIRMED", "summary": "Command injection via subprocess shell=True."},
                ],
            }),
            encoding="utf-8",
        )
        (rev_dir / "r2.json").write_text(
            json.dumps({
                "task_id": "task-beta",
                "findings": [
                    {"confidence": "CONFIRMED", "summary": "Missing lstat symlink check allowed outside file read."},
                    {"confidence": "SUSPECTED", "summary": "Ignored suspected-only note about shell=True."},
                ],
            }),
            encoding="utf-8",
        )
        (dec_dir / "2026-10-01--task-gamma.md").write_text(
            "## Summary\nFixed shell=True option-injection and added O_NOFOLLOW symlink guard.\n",
            encoding="utf-8",
        )

        # 1. Read-only mode writes zero files
        r_ro = distill_lessons(repo, min_occurrences=2, propose=False)
        assert r_ro["candidate_count"] >= 2, f"expected >=2 clusters: {r_ro}"
        assert r_ro["lint_promotion_count"] >= 2, f"expected lint promotion flags: {r_ro}"
        assert not (repo / ".secondmate").exists(), "read-only run created .secondmate unexpectedly"

        # 2. Refuses writing directly to bin/lessons
        try:
            distill_lessons(repo, min_occurrences=2, propose=True, out_dir=str(DEFAULT_LESSONS_DIR))
            raise AssertionError("expected refusal when --out-dir targets live bin/lessons")
        except ValueError:
            pass

        # 3. --propose stages drafts AND a real `lesson-lookup.py mint` in primary checkout accepts them!
        r_prop = distill_lessons(repo, min_occurrences=2, propose=True)
        staged = r_prop["candidates"][0]["staged_path"]
        assert staged and pathlib.Path(staged).is_file(), "expected staged markdown file"

        temp_lessons = repo / "custom_lessons"
        for subcat in ("debugging", "testing", "workflow"):
            (temp_lessons / subcat).mkdir(parents=True)
        env_mint = dict(env)
        env_mint["SM_LESSONS_DIR"] = str(temp_lessons)
        mint_proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT_DIR / "lesson-lookup.py"), "mint", "--file", staged],
            cwd=str(repo),
            env=env_mint,
            capture_output=True,
            text=True,
        )
        assert mint_proc.returncode == 0, f"lesson-lookup.py mint rejected generated draft: {mint_proc.stderr}\n{mint_proc.stdout}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("OK (distill-lessons selfcheck)")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv in (["--selfcheck"], ["selfcheck"]):
        return _run_selfcheck()

    parser = argparse.ArgumentParser(
        description="Read-only audit defect miner & human-reviewed lesson draft generator."
    )
    parser.add_argument("--repo", default=".", help="Target repository root containing audit/ (default: .)")
    parser.add_argument("--min-occurrences", "--min-cluster", dest="min_occurrences", type=int, default=2, help="Minimum distinct audit occurrences to form a candidate (default: 2)")
    parser.add_argument("--propose", action="store_true", help="Write staged candidate .md files to --out-dir (never bin/lessons/)")
    parser.add_argument("--out-dir", default=None, help="Staging directory for candidate drafts (default: <repo>/.secondmate/lesson-drafts when --propose is set)")
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    parser.add_argument("--selfcheck", action="store_true", help="Run built-in hermetic selfcheck")
    args = parser.parse_args(raw_argv)

    if args.selfcheck:
        return _run_selfcheck()

    try:
        repo = _validate_repo_root(args.repo)
        report = distill_lessons(
            repo=repo,
            min_occurrences=args.min_occurrences,
            propose=args.propose,
            out_dir=args.out_dir,
        )
    except ValueError as exc:
        print(f"distill-lessons: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"distill-lessons: scanned {report['scanned_observations']} audit record(s) -> "
            f"{report['candidate_count']} candidate(s), {report['lint_promotion_count']} lint-promotion candidate(s)"
        )
        for c in report["candidates"]:
            lint_tag = " [LINT-PROMOTE]" if c["lint_promotion_candidate"] else ""
            loc = f" -> {c['staged_path']}" if c["staged_path"] else ""
            print(f"  - {c['category']}/{c['slug']} (n={c['occurrences']}, {c['evidence']}){lint_tag}{loc}")
            if c["lint_promotion_candidate"] and c["lint_rule_hint"]:
                print(f"      lint hint: {c['lint_rule_hint']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
