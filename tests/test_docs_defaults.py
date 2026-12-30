import os, pathlib, re
import pytest
import yaml
from conftest import ROOT, load

PC = load("pr-review-context")
B = load("build-supervisor-context")
README = ROOT.joinpath("README.md").read_text(encoding="utf-8")
REFERENCE = ROOT.joinpath("docs", "REFERENCE.md").read_text(encoding="utf-8")
ARCH = ROOT.joinpath("docs", "ARCHITECTURE.md").read_text(encoding="utf-8")
WF = yaml.safe_load(ROOT.joinpath(".github", "workflows", "reusable-review.yml").read_text())
DOC_FILES = [
    "README.md",
    "docs/REFERENCE.md",
    "docs/ARCHITECTURE.md",
    "bin/pr-review-context.py",
    "bin/build-supervisor-context.py",
    "bin/pr-review-state.py",
    "bin/jira-pass-comment.py",
    "bin/run-supervised-review.sh",
    "bin/supervisor-prompt.md",
    ".github/workflows/reusable-review.yml",
]


def row(text, needle):
    """The table row line that documents `needle` (must exist in a Markdown table line)."""
    hits = [l for l in text.splitlines() if l.lstrip().startswith("|") and needle in l]
    assert hits, f"no table row mentions {needle}"
    return hits[0]


def test_documented_context_caps_equal_the_code_defaults():
    assert "docs/REFERENCE.md" in README
    for flag, default in PC.CAP_DEFAULTS:
        assert str(default) in row(REFERENCE, f"`--{flag}`"), flag
    r = row(REFERENCE, "`--max-tokens`")
    assert str(B.DEFAULT_TOKENS) in r and f"{B.DEFAULT_TOKENS * 3:,}" in r and f"{B.MIN_TOKENS}..{B.MAX_TOKENS}" in r and "SM_CONTEXT_MAX_TOKENS" in r
    assert str(B.DEFAULT_MAX_PATHS) in row(REFERENCE, "`--max-paths`")
    cfg = row(REFERENCE, "| `SM_CONTEXT_MAX_TOKENS` |")
    assert str(B.DEFAULT_TOKENS) in cfg and f"{B.MIN_TOKENS}..{B.MAX_TOKENS}" in cfg


def test_argparse_defaults_really_are_the_constants_that_are_documented(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(PC, "build", lambda a: seen.append(a))
    req = [tmp_path / n for n in ("a", "b", "c", "d")]
    assert PC.main(["build", "--pr", "p", "--pr-comments", "c", "--jira-issue", "j", "--jira-comments", "jc", "--trusted-login", "l", "--jira-key", "K-1",
                    "--out-context", "x", "--out-cursor", "y", "--out-waivers", "z"]) == 0
    assert {k: getattr(seen[0], k.replace("-", "_")) for k, _ in PC.CAP_DEFAULTS} == dict(PC.CAP_DEFAULTS)
    got = []
    monkeypatch.setattr(B, "build", lambda a: got.append(a))
    monkeypatch.delenv("SM_CONTEXT_MAX_TOKENS", raising=False)
    assert B.main(["build", "--review-context", "a", "--prior-md", "b", "--test-status", "c", "--base-sha", "d", "--repo", "e", "--jira-key", "K-1", "--out", "o", "--notice-out", "n"]) == 0
    assert got[0].max_paths == B.DEFAULT_MAX_PATHS and got[0].max_tokens is None and B.cap_bytes(got[0].max_tokens, got[0].max_bytes) == B.DEFAULT_TOKENS * 3


def test_the_builder_docstring_states_the_same_numbers():
    doc = B.__doc__
    assert str(B.DEFAULT_TOKENS) in doc and f"{B.DEFAULT_TOKENS * 3:,}" in doc and f"{B.MIN_TOKENS}..{B.MAX_TOKENS}" in doc


OBSOLETE = [r"\b6000\b", r"\b1500\b", r"\b3000\b(?!\.\.|, 800000)", r"\b20000\s+(total|chars|comment)", r"\bmax(imum)? 15\b", r"\b15 (full|comments|per)", r"\b50 listed\b",
            r"SM_CONTEXT_MAX_BYTES", r"at most 3 (other|attestation)", r"120000[- ]byte", r"ancestor-SHA"]
CAPWORDS = re.compile(r"cap|chars|per comment|full comments|listed|attestation|ancestor", re.I)


@pytest.mark.parametrize("path", DOC_FILES)
def test_no_obsolete_cap_values_in_docs_comments_or_help(path):
    """Stale numbers from earlier rounds (descriptions 6000/3000, 15 full comments, 1500/20000 chars, 120000 bytes, bytes env var) must not come back
    next to cap wording anywhere a human or a model reads them (docs, docstrings, comments, prompts, workflow text)."""
    bad = []
    for i, line in enumerate(ROOT.joinpath(path).read_text(encoding="utf-8").splitlines(), 1):
        if CAPWORDS.search(line) or "SM_CONTEXT_MAX_BYTES" in line:
            bad += [(i, p, line.strip()[:100]) for p in OBSOLETE if re.search(p, line)]
    assert not bad, bad


@pytest.mark.parametrize("doc_name,doc_text", [("README.md", README), ("docs/REFERENCE.md", REFERENCE)])
def test_numbers_are_stated_once_in_readme_prose(doc_name, doc_text):
    """Outside the single 'Context caps' table and the config-var row in docs/REFERENCE.md, neither README.md nor docs/REFERENCE.md prose may repeat the pr-review-context cap numbers."""
    own = {str(v) for _, v in PC.CAP_DEFAULTS if v >= 1000}
    for i, line in enumerate(doc_text.splitlines(), 1):
        if doc_name == "docs/REFERENCE.md" and line.lstrip().startswith("|") and ("`--" in line or "SM_CONTEXT_MAX_TOKENS" in line):
            continue
        hits = [n for n in own if re.search(rf"\b{n}\b", line)]
        assert not hits, (doc_name, i, hits, line[:120])


def test_readme_names_match_the_workflow_and_scripts():
    inputs = WF[True]["workflow_call"]["inputs"]
    for name in ("jira-comment-email-secret", "jira-comment-api-token-secret", "jira-comment-excluded-authors", "jira-acceptance-criteria-field"):
        assert name in inputs and f"`{name}`" in REFERENCE, name
    for secret in ("JIRA_COMMENT_EMAIL", "JIRA_COMMENT_API_TOKEN"): assert secret in WF[True]["workflow_call"]["secrets"] and secret in REFERENCE
    steps = {s.get("name") for s in WF["jobs"]["review"]["steps"]}
    for step in ("Select review mode", "Post pass comment to Jira", "Enforce review result"): assert step in steps and step in REFERENCE, step
    order = [s.get("name") for s in WF["jobs"]["review"]["steps"]]
    assert order.index("Post pass comment to Jira") == order.index("Enforce review result") - 1          # docs/REFERENCE.md: "just before `Enforce review result`"
    src = ROOT.joinpath("bin", "build-supervisor-context.py").read_text()
    for flag in ("--max-tokens", "--base-sha", "--max-paths"): assert flag in src and flag in REFERENCE, flag
    assert "SM_CONTEXT_MAX_TOKENS" in src and "SM_CONTEXT_MAX_BYTES" not in src
    pcs = ROOT.joinpath("bin", "pr-review-context.py").read_text()
    for flag, _ in PC.CAP_DEFAULTS: assert f"--{flag}" in REFERENCE and ("--" + flag in pcs or "CAP_DEFAULTS" in pcs)
    for script in ("pr-review-context", "jira-pass-comment", "build-supervisor-context", "review-attestation"):
        assert f"bin/{script}.py selfcheck" in REFERENCE and f"`bin/{script}.py`" in REFERENCE + ARCH, script           # the manual selfcheck command lists every new script
    for sub in ("select", "render", "prior-md", "history", "next-link"): assert f"`{sub}`" in row(REFERENCE, "`bin/pr-review-state.py`")
