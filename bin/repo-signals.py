#!/usr/bin/env python3
"""repo-signals.py -- deterministic stdlib git hotspot, co-change, and caller analysis.

  repo-signals.py [--repo DIR] [--paths PATH [PATH ...]] [--base-sha SHA]
                  [--max-commits 500] [--json]
  repo-signals.py --selfcheck | selfcheck

Reads strictly from git commit/tree objects (never opening working-tree files or following symlinks).
Always invokes git with -c core.fsmonitor=false -c core.hooksPath=/dev/null and -- before pathspecs.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import pathlib
import posixpath
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from typing import Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

SHA_RE = re.compile(r"\A[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
MAX_COMMITS_CAP = 5000
DEFAULT_MAX_COMMITS = 500
MAX_BLOB_BYTES = 512 * 1024
MAX_TOTAL_BLOB_BYTES = 10 * 1024 * 1024
MAX_CALLER_BLOBS = 300
MAX_COCHANGE_FILES_PER_COMMIT = 50
MAX_CHURN_FILES_PER_COMMIT = 100

_SCRUB_GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_CONFIG_PARAMETERS",
)

_SKIP_SUFFIXES = (
    ".lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    ".min.js",
    ".min.css",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".pdf",
    ".woff",
    ".woff2",
    ".ttf",
    ".zip",
    ".gz",
    ".tar",
)

_PY_DEF_RE = re.compile(r"^[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+([A-Za-z_][A-Za-z0-9_]*)", re.M)
_JS_DEF_RE = re.compile(
    r"^[ \t]*export[ \t]+(?:default[ \t]+)?(?:async[ \t]+)?(?:function|class|const|let|interface|type)[ \t]+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.M,
)
_GO_RS_DEF_RE = re.compile(r"^[ \t]*(?:pub[ \t]+)?(?:fn|func|struct|enum|trait|type)[ \t]+([A-Za-z_][A-Za-z0-9_]*)", re.M)


def _validate_team_mode() -> None:
    v = os.environ.get("SM_TEAM_MODE")
    if v not in (None, "", "0", "1"):
        raise ValueError(f"invalid SM_TEAM_MODE={v!r}: expected unset, 0, or 1")


def _clean_git_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB_GIT_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
    return env


def _default_git_runner(repo: str, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        check=True,
        env=_clean_git_env(),
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    return proc.stdout


def _normalize_query_path(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("path must be a string")
    s = raw.strip()
    if s.startswith("./"):
        s = s[2:]
    if not s or s.startswith("/") or s.startswith("-") or "\\" in s or "\x00" in s:
        raise ValueError(f"invalid or unsafe path: {raw!r}")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        raise ValueError(f"control character in path: {raw!r}")
    parts = s.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        raise ValueError(f"non-canonical or traversal path: {raw!r}")
    norm = posixpath.normpath(s)
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/"):
        raise ValueError(f"invalid normalized path: {raw!r}")
    return norm


def _is_skipped_asset(path: str) -> bool:
    low = path.lower()
    return any(low.endswith(suf) for suf in _SKIP_SUFFIXES)


def _resolve_commit(
    repo: str,
    base_sha: Optional[str],
    git_runner: Callable[..., bytes],
) -> Optional[str]:
    if base_sha is not None:
        if not isinstance(base_sha, str) or not SHA_RE.match(base_sha):
            raise ValueError("invalid --base-sha: must be a full lowercase hex SHA (40 or 64 chars)")
        typ = git_runner(repo, "cat-file", "-t", base_sha).decode("utf-8", "replace").strip()
        if typ != "commit":
            raise ValueError(f"--base-sha {base_sha} is not a commit object (got {typ!r})")
        return base_sha
    # Verify repo is a git repository first; handle unborn HEAD cleanly as empty repo.
    inside = git_runner(repo, "rev-parse", "--is-inside-work-tree").decode("utf-8", "replace").strip()
    if inside not in ("true", "false"):
        raise ValueError(f"not a git repository: {repo}")
    try:
        head = git_runner(repo, "rev-parse", "--verify", "-q", "HEAD^{commit}").decode("utf-8", "replace").strip()
    except subprocess.CalledProcessError:
        return None
    return head if SHA_RE.match(head) else None


def _tree_regular_blobs(
    repo: str,
    commit_sha: str,
    git_runner: Callable[..., bytes],
) -> Dict[str, Tuple[str, int]]:
    """Return {path: (blob_sha, size_bytes)} for regular 100644/100755 non-skipped blobs in commit_sha."""
    raw = git_runner(repo, "ls-tree", "-r", "-l", "-z", commit_sha, "--")
    blobs: Dict[str, Tuple[str, int]] = {}
    for rec in raw.split(b"\0"):
        if not rec:
            continue
        meta_b, sep, path_b = rec.partition(b"\t")
        if not sep:
            continue
        path = path_b.decode("utf-8", "replace")
        if not path or "\x00" in path or _is_skipped_asset(path):
            continue
        parts = meta_b.decode("utf-8", "replace").split()
        if len(parts) < 4:
            continue
        mode, typ, obj_sha, size_str = parts[0], parts[1], parts[2], parts[3]
        if mode not in ("100644", "100755") or typ != "blob" or not SHA_RE.match(obj_sha):
            continue
        try:
            size = int(size_str)
        except ValueError:
            continue
        if size < 0:
            continue
        blobs[path] = (obj_sha, size)
    return blobs


def _parse_commit_history(
    repo: str,
    commit_sha: str,
    max_commits: int,
    live_paths: Set[str],
    git_runner: Callable[..., bytes],
) -> Tuple[int, Counter, Dict[str, Counter], Counter]:
    """Scan up to max_commits non-merge commits from commit_sha.
    Returns (commits_scanned, churn_by_path, cochange_pairs, cochange_denom_by_path)."""
    raw = git_runner(
        repo,
        "log",
        "--no-merges",
        f"-n{max_commits}",
        "--no-ext-diff",
        "--no-textconv",
        "--pretty=format:SMCOMMIT%x00%H%x00",
        "-z",
        "--name-only",
        commit_sha,
        "--",
    )
    tokens = raw.split(b"\0")
    commits_scanned = 0
    churn: Counter = Counter()
    co_pairs: Dict[str, Counter] = defaultdict(Counter)
    co_denom: Counter = Counter()

    cur_files: List[str] = []

    def _flush(files: List[str]) -> None:
        if not files:
            return
        uniq = sorted({f for f in files if f in live_paths})
        if not uniq:
            return
        if len(uniq) <= MAX_CHURN_FILES_PER_COMMIT:
            for f in uniq:
                churn[f] += 1
        if 2 <= len(uniq) <= MAX_COCHANGE_FILES_PER_COMMIT:
            for f in uniq:
                co_denom[f] += 1
            for idx, a_path in enumerate(uniq):
                for b_path in uniq[idx + 1 :]:
                    co_pairs[a_path][b_path] += 1
                    co_pairs[b_path][a_path] += 1

    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # Format emits "SMCOMMIT\0<sha>\0<file1>\0<file2>\0SMCOMMIT\0<sha>..."
        # Note: git log -z separates commits with either \0 or \nSMCOMMIT depending on empty file list.
        text = tok.decode("utf-8", "replace")
        if text == "SMCOMMIT" or text.endswith("\nSMCOMMIT"):
            prefix = text[: -len("SMCOMMIT")].strip("\r\n")
            if prefix:
                cur_files.append(prefix)
            _flush(cur_files)
            cur_files = []
            commits_scanned += 1
            i += 2  # skip commit SHA token
            continue
        cleaned = text.strip("\r\n")
        if cleaned:
            cur_files.append(cleaned)
        i += 1
    _flush(cur_files)
    return commits_scanned, churn, co_pairs, co_denom


def _read_text_blobs(
    repo: str,
    targets: List[Tuple[str, str, int]],
    git_runner: Callable[..., bytes],
) -> Dict[str, str]:
    """Read regular text blobs up to MAX_BLOB_BYTES and aggregate MAX_TOTAL_BLOB_BYTES."""
    texts: Dict[str, str] = {}
    used = 0
    for path, blob_sha, size in targets:
        if size > MAX_BLOB_BYTES or used + size > MAX_TOTAL_BLOB_BYTES:
            continue
        try:
            data = git_runner(repo, "cat-file", "blob", blob_sha)
        except subprocess.CalledProcessError:
            continue
        if len(data) > MAX_BLOB_BYTES or b"\x00" in data[:8192]:
            continue
        used += len(data)
        texts[path] = data.decode("utf-8", "replace")
    return texts


def _extract_symbols(path: str, content: str) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()
    for rx in (_PY_DEF_RE, _JS_DEF_RE, _GO_RS_DEF_RE):
        for m in rx.finditer(content):
            sym = m.group(1)
            if len(sym) >= 3 and not sym.startswith("_") and sym not in seen:
                seen.add(sym)
                found.append(sym)
            if len(found) >= 12:
                return found
    return found


def _module_stems(path: str) -> List[str]:
    base = posixpath.basename(path)
    stem, _sep, _ext = base.rpartition(".")
    if not stem:
        stem = base
    cands = []
    if len(stem) >= 3 and stem not in ("index", "__init__", "main", "mod", "lib", "utils", "common"):
        cands.append(stem)
    no_ext = path.rsplit(".", 1)[0] if "." in base else path
    dotted = no_ext.replace("/", ".")
    if "/" in no_ext and len(dotted) >= 5:
        cands.append(dotted)
    return cands


def analyze_repo(
    repo: str,
    paths: Optional[Iterable[str]] = None,
    base_sha: Optional[str] = None,
    max_commits: int = DEFAULT_MAX_COMMITS,
    git_runner: Optional[Callable[..., bytes]] = None,
    include_hotspots_and_callers: bool = True,
) -> Dict[str, object]:
    _validate_team_mode()
    if not isinstance(max_commits, int) or not (1 <= max_commits <= MAX_COMMITS_CAP):
        raise ValueError(f"invalid --max-commits {max_commits}: must be 1..{MAX_COMMITS_CAP}")
    runner = git_runner or _default_git_runner
    queried = [_normalize_query_path(p) for p in (paths or [])]
    queried_set = set(queried)

    commit_sha = _resolve_commit(str(repo), base_sha, runner)
    if commit_sha is None:
        return {
            "schema_version": 1,
            "repo": os.path.abspath(str(repo)),
            "ref": "",
            "commits_scanned": 0,
            "queried_paths": queried,
            "hotspots": [],
            "cochange": [],
            "callers": [],
        }

    blobs = _tree_regular_blobs(str(repo), commit_sha, runner)
    live_paths = set(blobs.keys())
    commits_scanned, churn, co_pairs, co_denom = _parse_commit_history(
        str(repo), commit_sha, max_commits, live_paths, runner
    )

    # Co-change calculation (>= 3 shared commits and ratio >= 0.40)
    seed_paths = queried if queried else sorted(churn.keys(), key=lambda p: (-churn[p], p))[:25]
    cochange_rows: List[Dict[str, object]] = []
    for src_path in seed_paths:
        denom = co_denom.get(src_path, 0)
        if denom < 3:
            continue
        for partner, shared in co_pairs.get(src_path, {}).items():
            if shared < 3 or partner == src_path or partner not in live_paths:
                continue
            ratio = float(shared) / float(denom)
            if ratio < 0.40:
                continue
            p_denom = co_denom.get(partner, shared)
            union = max(1, denom + p_denom - shared)
            cochange_rows.append(
                {
                    "path": src_path,
                    "partner": partner,
                    "shared_commits": shared,
                    "target_commits": denom,
                    "partner_commits": p_denom,
                    "ratio": round(ratio, 3),
                    "jaccard": round(float(shared) / float(union), 3),
                    "missing_from_scope": bool(queried_set and partner not in queried_set),
                }
            )
    cochange_rows.sort(key=lambda r: (-float(r["ratio"]), -int(r["shared_commits"]), str(r["path"]), str(r["partner"])))
    cochange_rows = cochange_rows[:30]

    if not include_hotspots_and_callers:
        return {
            "schema_version": 1,
            "repo": os.path.abspath(str(repo)),
            "ref": commit_sha,
            "commits_scanned": commits_scanned,
            "queried_paths": queried,
            "hotspots": [],
            "cochange": cochange_rows,
            "callers": [],
        }

    # Read bounded set of blobs for LOC + caller detection
    # Rank candidates by churn + size so large/active files are measured accurately within cap.
    ranked_paths = sorted(
        blobs.keys(),
        key=lambda p: (0 if p in queried_set else 1, -churn.get(p, 0), -blobs[p][1], p),
    )[:MAX_CALLER_BLOBS]
    read_targets = [(p, blobs[p][0], blobs[p][1]) for p in ranked_paths]
    blob_texts = _read_text_blobs(str(repo), read_targets, runner)

    loc_by_path: Dict[str, int] = {}
    for p, (bsha, bsize) in blobs.items():
        if p in blob_texts:
            loc_by_path[p] = blob_texts[p].count("\n") + (1 if blob_texts[p] and not blob_texts[p].endswith("\n") else 0)
        else:
            # Deterministic byte-based estimate for un-read tail files without opening worktree
            loc_by_path[p] = max(1, bsize // 40) if bsize > 0 else 0

    all_paths_sorted_loc = sorted(blobs.keys(), key=lambda p: (-loc_by_path[p], p))
    all_paths_sorted_churn = sorted(blobs.keys(), key=lambda p: (-churn.get(p, 0), p))
    loc_rank = {p: idx + 1 for idx, p in enumerate(all_paths_sorted_loc)}
    churn_rank = {p: idx + 1 for idx, p in enumerate(all_paths_sorted_churn)}

    combined_sorted = sorted(
        blobs.keys(),
        key=lambda p: (loc_rank[p] + churn_rank[p], -churn.get(p, 0), -loc_by_path[p], p),
    )
    total_files = len(combined_sorted)
    hotspots_all: List[Dict[str, object]] = []
    for idx, p in enumerate(combined_sorted):
        if total_files <= 1:
            pct = 100.0 if churn.get(p, 0) > 0 else 0.0
        else:
            pct = round(100.0 * float(total_files - 1 - idx) / float(total_files - 1), 1)
        hotspots_all.append(
            {
                "path": p,
                "loc": loc_by_path[p],
                "churn": churn.get(p, 0),
                "loc_rank": loc_rank[p],
                "churn_rank": churn_rank[p],
                "combined_rank": loc_rank[p] + churn_rank[p],
                "percentile": pct,
                "is_top_5pct": bool(pct >= 95.0 and churn.get(p, 0) >= 2),
            }
        )

    if queried_set:
        hotspots_out = [h for h in hotspots_all if h["path"] in queried_set]
    else:
        hotspots_out = hotspots_all[:25]

    callers_out: List[Dict[str, object]] = []
    if queried:
        target_matchers: List[Tuple[str, str, str, re.Pattern]] = []
        for qp in queried:
            for stem in _module_stems(qp):
                esc = re.escape(stem)
                pat = re.compile(rf"(?:^\s*(?:from|import)\s+[^\n]*\b{esc}\b|require\(\s*['\"][^\n'\"]*{esc}['\"]\s*\)|from\s+['\"][^\n'\"]*{esc}['\"])", re.M)
                target_matchers.append((qp, stem, "import", pat))
            q_text = blob_texts.get(qp, "")
            for sym in _extract_symbols(qp, q_text):
                esc_s = re.escape(sym)
                pat_s = re.compile(rf"\b{esc_s}\s*\(")
                target_matchers.append((qp, sym, "call", pat_s))

        if target_matchers:
            for cand_path in sorted(blob_texts.keys()):
                if cand_path in queried_set:
                    continue
                ctext = blob_texts[cand_path]
                for qp, sym_name, kind, pat in target_matchers:
                    m = pat.search(ctext)
                    if m:
                        lineno = ctext.count("\n", 0, m.start()) + 1
                        callers_out.append(
                            {
                                "target": qp,
                                "caller_path": cand_path,
                                "line": lineno,
                                "symbol": sym_name,
                                "kind": kind,
                            }
                        )
                        if len(callers_out) >= 30:
                            break
                if len(callers_out) >= 30:
                    break

    return {
        "schema_version": 1,
        "repo": os.path.abspath(str(repo)),
        "ref": commit_sha,
        "commits_scanned": commits_scanned,
        "queried_paths": queried,
        "hotspots": hotspots_out,
        "cochange": cochange_rows,
        "callers": callers_out,
    }


def cochange_partners(
    repo: str,
    paths: Iterable[str],
    base_sha: str,
    max_commits: int = DEFAULT_MAX_COMMITS,
    git_runner: Optional[Callable[..., bytes]] = None,
) -> Set[str]:
    """Fast helper for build-supervisor-context.py: returns co-changing partner paths from base_sha."""
    norm_paths: List[str] = []
    for p in paths:
        try:
            norm_paths.append(_normalize_query_path(p))
        except ValueError:
            continue
    if not norm_paths:
        return set()
    res = analyze_repo(
        repo=repo,
        paths=norm_paths,
        base_sha=base_sha,
        max_commits=max_commits,
        git_runner=git_runner,
        include_hotspots_and_callers=False,
    )
    rows = res.get("cochange")
    if not isinstance(rows, list):
        return set()
    return {str(r["partner"]) for r in rows if isinstance(r, dict) and isinstance(r.get("partner"), str)}


def _format_human(report: Dict[str, object]) -> str:
    lines = [
        f"repo-signals ref={str(report.get('ref', ''))[:12] or 'unborn'} commits={report.get('commits_scanned', 0)}"
    ]
    hotspots = report.get("hotspots") or []
    if isinstance(hotspots, list) and hotspots:
        lines.append("hotspots:")
        for h in hotspots[:10]:
            flag = " [TOP-5%]" if h.get("is_top_5pct") else ""
            lines.append(
                f"  {h['path']}  loc={h['loc']} churn={h['churn']} pct={h['percentile']}%{flag}"
            )
    cochange = report.get("cochange") or []
    if isinstance(cochange, list) and cochange:
        lines.append("cochange:")
        for c in cochange[:10]:
            miss = " (missing-from-scope)" if c.get("missing_from_scope") else ""
            lines.append(
                f"  {c['path']} <-> {c['partner']}  shared={c['shared_commits']}/{c['target_commits']} ratio={c['ratio']}{miss}"
            )
    callers = report.get("callers") or []
    if isinstance(callers, list) and callers:
        lines.append("callers:")
        for cl in callers[:10]:
            lines.append(
                f"  {cl['caller_path']}:{cl['line']} -> {cl['target']} ({cl['kind']}:{cl['symbol']})"
            )
    return "\n".join(lines)


def selfcheck() -> int:
    orig_tm = os.environ.get("SM_TEAM_MODE")
    os.environ["SM_TEAM_MODE"] = "0"
    try:
        with tempfile.TemporaryDirectory(prefix="repo-signals-selfcheck-") as tmp:
            repo = pathlib.Path(tmp) / "repo"
            repo.mkdir()
            g = lambda *a: subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            g("init", "-q", "-b", "main")

            # 1. Unborn repo returns clean empty signals (never crashes)
            empty_rep = analyze_repo(str(repo))
            assert empty_rep["commits_scanned"] == 0 and empty_rep["hotspots"] == [] and empty_rep["cochange"] == []

            # 2. Populate multi-commit repo with co-changing pair (src/engine.py <-> src/schema.py),
            #    a caller (src/api.py calling compute_quote), a large hotspot, and a symlink (120000).
            (repo / "src").mkdir()
            for idx in range(4):
                (repo / "src" / "engine.py").write_text(
                    "\n".join([f"def compute_quote(val): return val + {idx}"] + [f"# pad {j}" for j in range(30)]) + "\n",
                    encoding="utf-8",
                )
                (repo / "src" / "schema.py").write_text(f"SCHEMA_VER = {idx}\n", encoding="utf-8")
                g("add", "src/engine.py", "src/schema.py")
                g("commit", "-qm", f"cochange-{idx}")

            (repo / "src" / "api.py").write_text(
                "from src.engine import compute_quote\n\ndef handle_req(x):\n    return compute_quote(x)\n",
                encoding="utf-8",
            )
            for idx in range(20):
                (repo / "src" / f"leaf_{idx}.py").write_text("X = 1\n", encoding="utf-8")
            os.symlink("/etc/passwd", str(repo / "src" / "evil_link.py"))
            g("add", "src")
            g("commit", "-qm", "add-api-leaves-and-symlink")
            head_sha = g("rev-parse", "HEAD")

            # Dirty working tree edit MUST NOT be seen when querying commit objects
            (repo / "src" / "api.py").write_text("# uncommitted working tree sabotage\n", encoding="utf-8")

            res = analyze_repo(str(repo), paths=["src/engine.py"], base_sha=head_sha, max_commits=100)
            assert res["commits_scanned"] == 5
            assert len(res["hotspots"]) == 1 and res["hotspots"][0]["path"] == "src/engine.py"
            assert res["hotspots"][0]["is_top_5pct"] is True
            partners = {r["partner"]: r for r in res["cochange"]}
            assert "src/schema.py" in partners
            assert partners["src/schema.py"]["shared_commits"] == 4
            assert partners["src/schema.py"]["missing_from_scope"] is True
            caller_paths = {c["caller_path"] for c in res["callers"]}
            assert "src/api.py" in caller_paths
            assert "src/evil_link.py" not in caller_paths

            # Reject bad --base-sha and unsafe paths before running git
            for bad_sha in ("--upload-pack=evil", "main", "deadbeef"):
                try:
                    analyze_repo(str(repo), base_sha=bad_sha)
                    raise AssertionError(f"accepted bad base_sha {bad_sha!r}")
                except ValueError:
                    pass
            for bad_path in ("../etc/passwd", "/abs/path.py", "-flag.py"):
                try:
                    analyze_repo(str(repo), paths=[bad_path], base_sha=head_sha)
                    raise AssertionError(f"accepted bad path {bad_path!r}")
                except ValueError:
                    pass

            # CLI invalid SM_TEAM_MODE fails closed (exit 2)
            bad_env = dict(os.environ, SM_TEAM_MODE="bogus")
            p_bad = subprocess.run(
                [sys.executable, "-B", __file__, "--repo", str(repo), "--json"],
                capture_output=True,
                text=True,
                env=bad_env,
            )
            assert p_bad.returncode == 2
        print("repo-signals selfcheck OK")
        return 0
    finally:
        if orig_tm is None:
            os.environ.pop("SM_TEAM_MODE", None)
        else:
            os.environ["SM_TEAM_MODE"] = orig_tm


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv in (["selfcheck"], ["--selfcheck"]):
        return selfcheck()

    parser = argparse.ArgumentParser(
        description="Deterministic git hotspot, co-change partner, and static caller signals."
    )
    parser.add_argument("--repo", default=".", help="repository directory (default: .)")
    parser.add_argument("--paths", nargs="*", default=[], help="repo-relative paths to analyze")
    parser.add_argument("--base-sha", help="full 40/64-hex commit SHA to read strictly from git objects")
    parser.add_argument(
        "--max-commits",
        type=int,
        default=DEFAULT_MAX_COMMITS,
        help=f"maximum non-merge commits to scan (default: {DEFAULT_MAX_COMMITS})",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON output")
    parser.add_argument("--selfcheck", action="store_true", help="run hermetic selfcheck")
    args = parser.parse_args(raw_argv)

    if args.selfcheck:
        return selfcheck()

    try:
        report = analyze_repo(
            repo=args.repo,
            paths=args.paths,
            base_sha=args.base_sha,
            max_commits=args.max_commits,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"repo-signals: ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_human(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
