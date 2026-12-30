#!/usr/bin/env python3
"""route-lenses.py -- deterministic specialist checker lens & tier router.

Inspects changed file paths, diff hunks, and (when available) repo-signals.py
hotspot percentiles to emit a deduplicated specialist `--lens` list and a
recommended risk tier (`light | normal | critical`).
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
import stat
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
LENSES_ROOT = SCRIPT_DIR / "lenses"

GIT_BASE_ENV_UNSET = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
MAX_DIFF_BYTES = 4 * 1024 * 1024

CI_PATH_RE = re.compile(
    r"(^|/)\.github/workflows/[^/]+\.(ya?ml)$"
    r"|(^|/)\.github/actions/(.+/)?action\.(ya?ml)$"
    r"|(^|/)\.gitlab-ci\.ya?ml$"
    r"|(^|/)Jenkinsfile$"
    r"|(^|/)\.circleci/config\.ya?ml$"
    r"|(^|/)azure-pipelines\.ya?ml$",
    re.IGNORECASE,
)
AUTH_PATH_RE = re.compile(
    r"(^|/)(auth|authn|authz|rbac|acl|permissions?|session|jwt|oauth|oidc|sso|iam|security|middleware)(/|[._-]|$)",
    re.IGNORECASE,
)
CRYPTO_PATH_RE = re.compile(r"(^|/)(crypto|kms|signing|tls|cert|keychain|vault)(/|[._-]|$)", re.IGNORECASE)
MIGRATION_PATH_RE = re.compile(
    r"(^|/)(migrations?|alembic|flyway|prisma|schema|ddl|firestore\.rules|firestore\.indexes)(/|[._-]|$)"
    r"|\.(openapi|swagger)\.(json|ya?ml)$"
    r"|(^|/)(openapi|swagger)\.(json|ya?ml)$",
    re.IGNORECASE,
)
DEP_LOCK_PATH_RE = re.compile(
    r"(^|/)(package\.json|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|pyproject\.toml|requirements[^/]*\.txt|Pipfile(\.lock)?|Cargo\.(toml|lock)|go\.(mod|sum)|Gemfile(\.lock)?)$"
)
LLM_PATH_RE = re.compile(
    r"(^|/)(prompts?|llm|agents?|mcp|rag|embeddings?|lenses|skills)(/|[._-]|$)"
    r"|(checker-prompt|supervisor-prompt|SKILL)\.md$",
    re.IGNORECASE,
)
VENDOR_PATH_RE = re.compile(
    r"(^|/)(vendor|third[_-]?party|extern|generated)(/|$)|\.min\.(js|css)$",
    re.IGNORECASE,
)
DOC_ONLY_RE = re.compile(r"\.(md|rst|txt|adoc)$", re.IGNORECASE)
TEST_FILE_RE = re.compile(r"(^|/)(tests?|__tests__|spec|evals)/|(^|/)test_[^/]+|[^/]+_test\.[A-Za-z0-9]+$|\.(test|spec)\.[A-Za-z0-9]+$")

# Content regexes over added/removed hunk lines (avoid \b adjacent to non-word symbols @, $, [, ()
AUTH_HUNK_RE = re.compile(
    r"(\b(?:jwt|oauth|authorize|check_permission|has_role|is_admin|current_user|set_cookie|authenticate|"
    r"http\.HandleFunc|RequireAuth|Bearer)\b"
    r"|\bsession\s*\["
    r"|(?:^|[^A-Za-z0-9_])@(?:app|router)\.(?:get|post|put|patch|delete)\b"
    r"|\brouter\.(?:get|post|put|patch|delete)\b)",
    re.IGNORECASE,
)
INJECTION_HUNK_RE = re.compile(
    r"(\b(?:subprocess\.(?:run|Popen|call|check_output)|os\.(?:system|popen)|child_process\.(?:exec|execSync|spawn)|"
    r"render_template_string|innerHTML|dangerouslySetInnerHTML|tarfile\.open|zipfile\.ZipFile|shutil\.unpack_archive)\b"
    r"|\bshell\s*=\s*True\b"
    r"|\b(?:eval|exec)\s*\("
    r"|\bnew\s+Function\s*\("
    r"|\b(?:SELECT\s+.+\s+FROM|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\s+)",
    re.IGNORECASE,
)
SSRF_HUNK_RE = re.compile(
    r"\b(urllib\.request|requests\.(?:get|post|put|delete|request)|httpx\.(?:get|post|Client|AsyncClient)|"
    r"aiohttp\.ClientSession|axios\.(?:get|post|request)|xml\.etree|lxml\.etree|defusedxml|webhook)\b",
    re.IGNORECASE,
)
DESER_HUNK_RE = re.compile(
    r"(\b(?:pickle\.(?:loads?|Unpickler)|yaml\.(?:load|unsafe_load)|marshal\.loads?|shelve\.open|"
    r"ObjectInputStream|readObject|jsonpickle)\b|\bunserialize\s*\()",
    re.IGNORECASE,
)
SECRETS_HUNK_RE = re.compile(
    r"\b(SECRET|API_KEY|PRIVATE_KEY|ACCESS_TOKEN|PASSWORD|AWS_SECRET|verify\s*=\s*False|"
    r"NODE_TLS_REJECT_UNAUTHORIZED|Access-Control-Allow-Origin|CORS)\b"
)
LLM_HUNK_RE = re.compile(
    r"\b(system[_-]?prompt|append-system-prompt|tool_calls|mcp_server|anthropic|openai|bedrock|"
    r"untrusted_live_diff|prompt[_-]?injection|ChatCompletion)\b",
    re.IGNORECASE,
)
CONCURRENCY_HUNK_RE = re.compile(
    r"\b(threading\.(?:Thread|Lock|RLock|Event|Semaphore)|multiprocessing\.|asyncio\.(?:gather|create_task|Lock|Queue)|"
    r"concurrent\.futures|fcntl\.flock|os\.O_EXCL|Promise\.(?:all|race)|goroutine|chan|tokio::|Mutex|RwLock|"
    r"FOR\s+UPDATE|idempoten|retry|deadlock|killpg)\b",
    re.IGNORECASE,
)
MIGRATION_HUNK_RE = re.compile(
    r"\b(ALTER\s+TABLE|DROP\s+COLUMN|DROP\s+TABLE|CREATE\s+INDEX|ADD\s+COLUMN|os\.environ|process\.env|"
    r"SCHEMA_VERSION|feature[_-]?flag|backfill|deprecated|openapi|swagger)\b",
    re.IGNORECASE,
)
PARSER_HUNK_RE = re.compile(
    r"\b(ast\.parse|json\.loads|argparse\.ArgumentParser|re\.compile|pydantic|BaseModel|dataclass|serialize|parse_)"
)
CI_CRITICAL_HUNK_RE = re.compile(
    r"(\b(?:pull_request_target|workflow_run)\b|\bpermissions\s*:|\bid-token\s*:\s*write\b|\bcontents\s*:\s*write\b|\$\{\{\s*github\.event\.)"
)


def _clean_git_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_BASE_ENV_UNSET}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LITERAL_PATHSPECS"] = "1"
    env["LC_ALL"] = "C"
    return env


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


def _validate_git_ref(ref: str, flag_name: str) -> str:
    if not ref or "\x00" in ref or "\n" in ref or "\r" in ref:
        raise ValueError(f"invalid {flag_name}: empty or control char")
    if ref.startswith("-"):
        raise ValueError(f"invalid {flag_name} {ref!r}: must not start with '-'")
    if ".." in ref or "@{" in ref:
        raise ValueError(f"invalid {flag_name} {ref!r}: pass a single commit-ish, not a range/reflog")
    return ref


def _validate_rel_paths(paths: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for raw in paths:
        if not raw:
            continue
        p = raw.strip()
        if not p:
            continue
        if "\x00" in p or p.startswith("-") or p.startswith(":"):
            raise ValueError(f"invalid path {p!r} (leading '-' or ':' pathspec magic refused)")
        norm = os.path.normpath(p).replace("\\", "/")
        if norm.startswith("../") or norm == ".." or norm.startswith("/"):
            raise ValueError(f"path must be repo-relative inside repo: {p!r}")
        if norm == ".":
            continue
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _run_git(repo: pathlib.Path, args: Sequence[str], binary: bool = False) -> subprocess.CompletedProcess:
    cmd = [
        "git",
        "-C",
        str(repo),
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        *args,
    ]
    return subprocess.run(cmd, env=_clean_git_env(), capture_output=True, text=not binary)


def _discover_available_lenses(lenses_root: pathlib.Path = LENSES_ROOT) -> Set[str]:
    found: Set[str] = set()
    if not lenses_root.is_dir():
        return found
    for role_dir in sorted(lenses_root.iterdir()):
        if not role_dir.is_dir() or role_dir.is_symlink():
            continue
        for md in sorted(role_dir.glob("*.md")):
            if md.name == "ROUTER.md" or md.is_symlink():
                continue
            found.add(f"{role_dir.name}/{md.stem}")
    return found


def _load_repo_signals_hotspots(
    repo: pathlib.Path, base_sha: str, code_paths: Sequence[str]
) -> Dict[str, Dict[str, Any]]:
    rs_path = SCRIPT_DIR / "repo-signals.py"
    if not rs_path.is_file() or not code_paths:
        return {}
    try:
        spec = importlib.util.spec_from_file_location("sm_repo_signals", str(rs_path))
        if spec is None or spec.loader is None:
            return {}
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        res = mod.analyze_repo_signals(
            repo=repo,
            paths=list(code_paths)[:50],
            base_ref=base_sha,
            max_commits=250,
        )
        out: Dict[str, Dict[str, Any]] = {}
        for h in res.get("hotspots", []):
            if isinstance(h, dict) and isinstance(h.get("path"), str):
                out[h["path"]] = h
        return out
    except Exception:
        return {}


def route_lenses(
    repo: pathlib.Path,
    base_ref: Optional[str] = None,
    head_ref: str = "HEAD",
    explicit_paths: Optional[Sequence[str]] = None,
    max_lenses: int = 8,
    lenses_root: pathlib.Path = LENSES_ROOT,
) -> Dict[str, Any]:
    if type(max_lenses) is not int or max_lenses < 1 or max_lenses > 64:
        raise ValueError("--max-lenses must be an integer in 1..64")

    available = _discover_available_lenses(lenses_root)
    rel_paths = _validate_rel_paths(explicit_paths or [])

    changed_files: List[str] = []
    added_files: Set[str] = set()
    added_lines: List[str] = []
    removed_lines: List[str] = []
    resolved_base: Optional[str] = None

    if base_ref is not None:
        base_clean = _validate_git_ref(base_ref, "--base")
        head_clean = _validate_git_ref(head_ref, "--head")
        rb = _run_git(repo, ["rev-parse", "--verify", "-q", f"{base_clean}^{{commit}}"])
        if rb.returncode != 0:
            raise ValueError(f"cannot resolve --base commit {base_clean!r} in {repo}")
        resolved_base = rb.stdout.strip()
        rh = _run_git(repo, ["rev-parse", "--verify", "-q", f"{head_clean}^{{commit}}"])
        if rh.returncode != 0:
            raise ValueError(f"cannot resolve --head commit {head_clean!r} in {repo}")
        resolved_head = rh.stdout.strip()

        ns_args = ["diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-status", "-z", resolved_base, resolved_head, "--"]
        if rel_paths:
            ns_args.extend(rel_paths)
        ns_proc = _run_git(repo, ns_args, binary=True)
        if ns_proc.returncode != 0:
            raise ValueError(f"git diff --name-status failed: {ns_proc.stderr.decode('utf-8', 'replace').strip()}")
        toks = ns_proc.stdout.split(b"\x00")
        idx = 0
        seen_cf: Set[str] = set()
        while idx + 1 < len(toks):
            st_tok = toks[idx].decode("utf-8", "replace")
            p_tok = toks[idx + 1].decode("utf-8", "replace")
            idx += 2
            if not st_tok or not p_tok:
                continue
            if p_tok not in seen_cf:
                seen_cf.add(p_tok)
                changed_files.append(p_tok)
            if st_tok.startswith("A"):
                added_files.add(p_tok)

        diff_args = ["diff", "--no-renames", "--no-ext-diff", "--no-textconv", "-U0", resolved_base, resolved_head, "--"]
        if rel_paths:
            diff_args.extend(rel_paths)
        diff_proc = _run_git(repo, diff_args, binary=True)
        if diff_proc.returncode == 0 and diff_proc.stdout:
            raw_diff = diff_proc.stdout[:MAX_DIFF_BYTES].decode("utf-8", "replace")
            for line in raw_diff.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    added_lines.append(line[1:])
                elif line.startswith("-") and not line.startswith("---"):
                    removed_lines.append(line[1:])
    elif rel_paths:
        changed_files = list(rel_paths)
    else:
        raise ValueError("either --base <ref> or --paths <path...> is required")

    lens_reasons: Dict[str, List[str]] = {}
    lens_priority: Dict[str, int] = {}

    def _add(lens_id: str, prio: int, reason: str) -> None:
        if available and lens_id not in available:
            return
        if lens_id not in lens_reasons:
            lens_reasons[lens_id] = []
            lens_priority[lens_id] = prio
        else:
            lens_priority[lens_id] = min(lens_priority[lens_id], prio)
        if reason not in lens_reasons[lens_id]:
            lens_reasons[lens_id].append(reason)

    tier = "normal"
    tier_reasons: List[str] = []

    def _escalate_critical(reason: str) -> None:
        nonlocal tier
        tier = "critical"
        if reason not in tier_reasons:
            tier_reasons.append(reason)

    if not changed_files:
        return {
            "lenses": [],
            "recommended_tier": "light",
            "tier_reasons": ["no changed files in scope"],
            "lens_reasons": {},
            "changed_files": [],
            "hotspots": [],
        }

    non_doc_files = [
        f for f in changed_files
        if not DOC_ONLY_RE.search(f)
        or f.startswith("bin/")
        or f.startswith("skills/")
        or LLM_PATH_RE.search(f)
        or CI_PATH_RE.search(f)
    ]
    code_or_script_files = [
        f for f in changed_files
        if not DOC_ONLY_RE.search(f) and not TEST_FILE_RE.search(f)
    ]

    if not non_doc_files:
        tier = "light"
        tier_reasons.append("documentation-only change outside executable prompts/skills")
        _add("reverse-engineer/intent-vs-impl", 50, "verify documentation claims match implementation")
        return {
            "lenses": [k for k in sorted(lens_reasons.keys(), key=lambda x: (lens_priority[x], x))],
            "recommended_tier": tier,
            "tier_reasons": tier_reasons,
            "lens_reasons": lens_reasons,
            "changed_files": changed_files,
            "hotspots": [],
        }

    # Path-driven routing
    top_dirs: Set[str] = set()
    for f in changed_files:
        parts = f.split("/")
        if len(parts) > 1:
            top_dirs.add(parts[0] + ("/" + parts[1] if parts[0] in ("src", "lib", "app", "packages", "services", "bin") and len(parts) > 2 else ""))
        else:
            top_dirs.add(".")

        if CI_PATH_RE.search(f):
            _add("redteam/ci-workflows", 5, f"CI/workflow path touched: {f}")
            _add("redteam/secrets-supply-chain", 12, f"CI/supply-chain surface touched: {f}")
            _escalate_critical(f"CI workflow modified: {f}")
        if AUTH_PATH_RE.search(f):
            _add("redteam/access-control", 6, f"auth/access-control path touched: {f}")
            _add("qa/integration-seams", 35, f"auth/API boundary touched: {f}")
            _add("qa/risk-flagging", 36, f"high-blast-radius auth surface: {f}")
            _escalate_critical(f"auth/RBAC surface modified: {f}")
        if CRYPTO_PATH_RE.search(f):
            _add("redteam/secrets-supply-chain", 8, f"crypto/secrets path touched: {f}")
            _escalate_critical(f"crypto/trust path modified: {f}")
        if MIGRATION_PATH_RE.search(f):
            _add("qa/migration-compat", 20, f"schema/migration/OpenAPI path touched: {f}")
            _add("qa/risk-flagging", 36, f"schema/API compatibility surface: {f}")
        if DEP_LOCK_PATH_RE.search(f):
            _add("redteam/secrets-supply-chain", 10, f"dependency manifest/lockfile touched: {f}")
        if LLM_PATH_RE.search(f):
            _add("redteam/llm", 9, f"prompt/agent/skill surface touched: {f}")
            _add("qa/behavioral-contracts", 32, f"prompt/agent behavioral contract touched: {f}")
        if VENDOR_PATH_RE.search(f):
            _add("reverse-engineer/unknown-code", 40, f"vendored/generated/minified path touched: {f}")

    # Hunk-driven routing
    added_blob = "\n".join(added_lines)
    both_blob = "\n".join(added_lines + removed_lines)

    if CI_CRITICAL_HUNK_RE.search(both_blob):
        _add("redteam/ci-workflows", 4, "CI workflow trigger/permissions/expression hunk")
        _escalate_critical("privileged CI trigger/permissions/expression modified")
    if AUTH_HUNK_RE.search(both_blob):
        _add("redteam/access-control", 7, "HTTP route / auth / permission check in diff hunk")
        _add("qa/integration-seams", 35, "endpoint/auth seam in diff hunk")
        if re.search(r"(\b(?:jwt|oauth|authorize|check_permission|has_role|is_admin|authenticate)\b|\bsession\s*\[)", both_blob, re.IGNORECASE):
            _escalate_critical("authentication/authorization logic modified in diff")
    if INJECTION_HUNK_RE.search(added_blob):
        _add("redteam/injection", 8, "command/SQL/template/eval/archive sink in added lines")
    if SSRF_HUNK_RE.search(added_blob):
        _add("redteam/server-side-requests", 9, "outbound HTTP/XML/webhook call in added lines")
    if DESER_HUNK_RE.search(added_blob):
        _add("redteam/deserialization", 8, "deserialization primitive in added lines")
        _escalate_critical("untrusted deserialization primitive in diff")
    if SECRETS_HUNK_RE.search(both_blob):
        _add("redteam/secrets-supply-chain", 11, "secret/TLS/CORS token in diff hunk")
    if LLM_HUNK_RE.search(both_blob):
        _add("redteam/llm", 9, "LLM/prompt/tool-loop construct in diff hunk")
    if CONCURRENCY_HUNK_RE.search(both_blob):
        _add("qa/concurrency-races", 18, "locking/async/process/retry/transaction construct in diff hunk")
    if MIGRATION_HUNK_RE.search(both_blob):
        _add("qa/migration-compat", 20, "DDL/env-var/schema/flag compatibility signal in diff hunk")
    if PARSER_HUNK_RE.search(added_blob):
        _add("qa/behavioral-contracts", 33, "parser/AST/serializer contract in added lines")

    # Structural / multi-module & hotspot signals
    if len(top_dirs) >= 3 or len(code_or_script_files) >= 4:
        _add("architecture/boundaries", 28, f"change spans {len(top_dirs)} module areas / {len(code_or_script_files)} non-test files")
        _add("architecture/coupling", 29, "multi-module change: inspect co-change & coupling")
        _add("qa/integration-seams", 34, "cross-module seam verification")

    if added_files and any(not DOC_ONLY_RE.search(f) and not TEST_FILE_RE.search(f) for f in added_files):
        _add("research/prior-art", 45, "net-new non-test file(s) added: check repo/stdlib reuse")
        _add("research/groundedness", 46, "verify APIs/flags used in net-new module(s)")

    if len(added_lines) >= 60:
        _add("reverse-engineer/dataflow", 42, f"{len(added_lines)} added lines: trace end-to-end data/control flow")

    # Baseline QA & intent verification for any code/script/prompt change
    _add("qa/test-reality", 22, "baseline: verify tests fail-before/pass-after and are non-vacuous")
    _add("qa/coverage", 24, "baseline: verify changed branches and error paths have coverage")
    _add("reverse-engineer/intent-vs-impl", 26, "baseline: verify code matches stated intent and nothing extra")

    hotspots_out: List[Dict[str, Any]] = []
    if resolved_base is not None and code_or_script_files:
        hs_map = _load_repo_signals_hotspots(repo, resolved_base, code_or_script_files)
        for f in code_or_script_files:
            info = hs_map.get(f)
            if not info:
                continue
            hotspots_out.append(info)
            if info.get("is_top_5pct") or float(info.get("hotspot_score", 0.0)) >= 75.0:
                _add("qa/risk-flagging", 19, f"hotspot touched ({f}, score={info.get('hotspot_score')})")
                _escalate_critical(f"top git churn/LOC hotspot modified: {f}")

    if not tier_reasons:
        tier_reasons.append("standard code/prompt diff without critical auth/CI/hotspot triggers")

    # Sort deterministically by (is_not_redteam, priority, lens_id).
    # Security carve-out: redteam/* lenses are NEVER evicted by --max-lenses!
    all_sorted = sorted(
        lens_reasons.keys(),
        key=lambda lid: (0 if lid.startswith("redteam/") else 1, lens_priority[lid], lid),
    )
    redteam_selected = [lid for lid in all_sorted if lid.startswith("redteam/")]
    other_selected = [lid for lid in all_sorted if not lid.startswith("redteam/")]
    remaining_slots = max(0, max_lenses - len(redteam_selected))
    final_lenses = redteam_selected + other_selected[:remaining_slots]
    kept_reasons = {lid: lens_reasons[lid] for lid in final_lenses}

    return {
        "lenses": final_lenses,
        "recommended_tier": tier,
        "tier_reasons": tier_reasons,
        "lens_reasons": kept_reasons,
        "changed_files": changed_files,
        "hotspots": hotspots_out,
    }


def _run_selfcheck() -> int:
    avail = _discover_available_lenses()
    for expected in (
        "redteam/ci-workflows",
        "redteam/injection",
        "redteam/access-control",
        "qa/concurrency-races",
        "qa/migration-compat",
        "qa/test-reality",
        "architecture/boundaries",
    ):
        assert expected in avail, f"missing expected lens file for {expected}"

    tmp = tempfile.mkdtemp(prefix="sm-route-lenses-")
    try:
        repo = pathlib.Path(tmp) / "repo"
        repo.mkdir(mode=0o700)
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, env=_clean_git_env())

        (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        (repo / "app.py").write_text("def hello():\n    return 'ok'\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=_clean_git_env())

        # 1. Docs-only commit -> light tier, intent-vs-impl only
        (repo / "README.md").write_text("# Demo\nUpdated docs.\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "docs"], check=True, env=_clean_git_env())
        r_docs = route_lenses(repo, base_ref="HEAD~1")
        assert r_docs["recommended_tier"] == "light", f"expected light tier on docs: {r_docs}"
        assert r_docs["lenses"] == ["reverse-engineer/intent-vs-impl"], f"unexpected docs lenses: {r_docs}"

        # 2. CI workflow + SQL/subprocess + lock + migration -> critical + all matching lenses, redteam non-evictable
        wf_dir = repo / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "ci.yml").write_text(
            "on: pull_request_target\npermissions:\n  contents: write\njobs:\n  b:\n    runs-on: ubuntu-latest\n",
            encoding="utf-8",
        )
        auth_dir = repo / "auth"
        auth_dir.mkdir()
        (auth_dir / "handler.py").write_text(
            "import fcntl, pickle, requests, subprocess\n"
            "def login(req, db):\n"
            "    fcntl.flock(1, fcntl.LOCK_EX)\n"
            "    subprocess.run(req, shell=True)\n"
            "    requests.get(req)\n"
            "    pickle.loads(b'x')\n"
            "    db.execute('ALTER TABLE users ADD COLUMN role TEXT')\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_git_env())
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "risky"], check=True, env=_clean_git_env())

        r_risk = route_lenses(repo, base_ref="HEAD~1", max_lenses=12)
        assert r_risk["recommended_tier"] == "critical", f"expected critical tier: {r_risk}"
        for must_have in (
            "redteam/ci-workflows",
            "redteam/access-control",
            "redteam/injection",
            "redteam/server-side-requests",
            "redteam/deserialization",
            "qa/concurrency-races",
            "qa/migration-compat",
            "qa/test-reality",
        ):
            assert must_have in r_risk["lenses"], f"expected {must_have} in {r_risk['lenses']}"

        # Verify redteam/* non-eviction even when --max-lenses=2
        r_capped = route_lenses(repo, base_ref="HEAD~1", max_lenses=2)
        for rt in ("redteam/ci-workflows", "redteam/access-control", "redteam/injection", "redteam/deserialization"):
            assert rt in r_capped["lenses"], f"redteam lens {rt} must never be evicted by --max-lenses"

        # Verify non-word boundary regex regressions (Pipfile, github.event.*, @app.post, session[, eval(, unserialize()
        assert DEP_LOCK_PATH_RE.search("Pipfile") and DEP_LOCK_PATH_RE.search("Pipfile.lock")
        assert CI_PATH_RE.search(".github/actions/build/action.yml")
        assert CI_CRITICAL_HUNK_RE.search('run: echo "${{ github.event.issue.title }}"')
        assert AUTH_HUNK_RE.search('@app.post("/admin")') and AUTH_HUNK_RE.search('session["uid"]')
        assert INJECTION_HUNK_RE.search('eval("alert(1)")') and INJECTION_HUNK_RE.search('new Function("return 1")')
        assert DESER_HUNK_RE.search('unserialize($_POST["x"])')

        # Option injection on --base must fail closed
        try:
            route_lenses(repo, base_ref="--output=/tmp/pwn")
            raise AssertionError("expected ValueError on leading-dash --base")
        except ValueError:
            pass
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)

    print("OK (route-lenses selfcheck)")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv in (["--selfcheck"], ["selfcheck"]):
        return _run_selfcheck()

    parser = argparse.ArgumentParser(
        description="Deterministic specialist checker lens and risk-tier router."
    )
    parser.add_argument("--repo", default=".", help="Target git repository root (default: .)")
    parser.add_argument("--base", dest="base_ref", default=None, help="Base git commit-ish for diff analysis")
    parser.add_argument("--head", dest="head_ref", default="HEAD", help="Head git commit-ish (default: HEAD)")
    parser.add_argument("--paths", nargs="*", default=[], help="Optional repo-relative paths to scope or pre-diff route")
    parser.add_argument("--max-lenses", type=int, default=8, help="Cap non-redteam lenses (redteam/* never evicted)")
    parser.add_argument("--csv", action="store_true", help="Print comma-separated lens IDs only")
    parser.add_argument("--json", action="store_true", help="Print full JSON routing report")
    parser.add_argument("--selfcheck", action="store_true", help="Run built-in hermetic selfcheck")
    args = parser.parse_args(raw_argv)

    if args.selfcheck:
        return _run_selfcheck()

    try:
        repo = _validate_repo_root(args.repo)
        res = route_lenses(
            repo=repo,
            base_ref=args.base_ref,
            head_ref=args.head_ref,
            explicit_paths=args.paths,
            max_lenses=args.max_lenses,
        )
    except ValueError as exc:
        print(f"route-lenses: {exc}", file=sys.stderr)
        return 2

    if args.csv:
        print(",".join(res["lenses"]))
    elif args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(f"recommended_tier: {res['recommended_tier']}")
        print(f"lenses: {','.join(res['lenses']) if res['lenses'] else '(none)'}")
        for lid in res["lenses"]:
            reasons = "; ".join(res["lens_reasons"].get(lid, []))
            print(f"  - {lid}: {reasons}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
