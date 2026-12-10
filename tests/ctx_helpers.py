"""Shared helpers for the supervisor-context tests (base-commit attestations, tmp git repos, CLI runner)."""
import json, os, pathlib, subprocess
from conftest import load, run

A = load("review-attestation")
KEY = "PROJ-1"
MARK_FULL, MARK_OTHER = "MATCHING-ATTESTATION-BODY", "OTHER-ATTESTATION-BODY"


def att(key, task, checked="c" * 40, size=2973, reviewed_at="2026-01-01T00:00:00Z", marker=MARK_OTHER, findings=(), diagnostic=""):
    v = {"schema_version": 1, "task_id": task, "jira_key": key, "base_sha": "a" * 40, "checked_sha": checked, "verdict": "pass",
         "checker": {"harness": "pi", "provider": "p", "model": "m"},
         "review_rounds": [{"number": 1, "verdict": "pass", "findings": list(findings), "diagnostic": diagnostic, "lens_coverage": {}}],
         "tests": [marker], "reviewed_at": reviewed_at}
    pad = size - len(json.dumps(v, indent=2)) - 20
    v["tests"].append("x" * max(pad, 0))
    assert A.validate(v) == []
    return json.dumps(v, indent=2) + "\n"


def git(d, *a):
    return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()


def put_files(d, files):
    """files: path -> text | ("symlink", target) | ("submodule", sha)"""
    for name, content in files.items():
        p = pathlib.Path(d, name); p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, tuple) and content[0] == "symlink": p.symlink_to(content[1])
        elif isinstance(content, tuple): pass
        else: p.write_text(content)
    paths = [n for n, c in files.items() if not (isinstance(c, tuple) and c[0] == "submodule")]
    if paths: git(d, "add", "-f", "--", *paths)
    for name, content in files.items():       # gitlinks via cacheinfo (no checkout on disk)
        if isinstance(content, tuple) and content[0] == "submodule": git(d, "update-index", "--add", "--cacheinfo", f"160000,{content[1]},{name}")


def mkrepo(tmp, changes=None, base_files=None, name="repo"):
    """Commit 1 = base (a.txt + base_files, e.g. audit/reviews/*.json); commit 2 = the PR (changes). Returns (repo, base_sha)."""
    d = pathlib.Path(tmp).joinpath(name); d.mkdir(exist_ok=True)
    git(d, "init", "-q"); put_files(d, {"a.txt": "1\n", **(base_files or {})}); git(d, "commit", "-qm", "base")
    base = git(d, "rev-parse", "HEAD")
    if changes: put_files(d, changes); git(d, "commit", "-qm", "pr")
    return d, base


def text(p): return pathlib.Path(p).read_text(encoding="utf-8")


def build(tmp, repo, base, cap_tokens=None, env=None, review="# review ctx\nbody\n", prior="No prior.\n", name="o", extra=(), max_bytes=None, key=KEY):
    d = pathlib.Path(tmp); d.joinpath("rc.md").write_text(review); d.joinpath("pr.md").write_text(prior)
    e = {k: v for k, v in os.environ.items() if k not in ("SM_CONTEXT_MAX_TOKENS", "SM_CONTEXT_MAX_BYTES")}; e.update(env or {})
    args = ["build", "--review-context", d / "rc.md", "--prior-md", d / "pr.md", "--test-status", "pass", "--base-sha", base, "--repo", repo,
            "--jira-key", key, "--out", d / f"{name}.md", "--notice-out", d / f"{name}-notice.md", "--report-out", d / f"{name}-report.json", *extra]
    if cap_tokens is not None: args += ["--max-tokens", cap_tokens]
    if max_bytes is not None: args += ["--max-bytes", max_bytes]
    r = run("build-supervisor-context.py", *args, env=e)
    return r, d / f"{name}.md", d / f"{name}-notice.md"
