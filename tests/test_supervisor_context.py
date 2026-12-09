import json, os, pathlib, subprocess
import pytest
from conftest import ROOT, load, run, report, render, write_json

B = load("build-supervisor-context")
A = load("review-attestation")
KEY = "PROJ-1"
MARK_FULL, MARK_OTHER = "MATCHING-ATTESTATION-BODY", "OTHER-ATTESTATION-BODY"
DIFF_LINE = "\n## Current diff (lockfile contents omitted)\n"


def att(key, task, checked="c" * 40, size=2973, reviewed_at="2026-01-01T00:00:00Z", marker=MARK_OTHER):
    v = {"schema_version": 1, "task_id": task, "jira_key": key, "base_sha": "a" * 40, "checked_sha": checked, "verdict": "pass",
         "checker": {"harness": "pi", "provider": "p", "model": "m"},
         "review_rounds": [{"number": 1, "verdict": "pass", "findings": [], "diagnostic": "", "lens_coverage": {}}],
         "tests": [marker], "reviewed_at": reviewed_at}
    pad = size - len(json.dumps(v, indent=2)) - 20
    v["tests"].append("x" * max(pad, 0))
    assert A.validate(v) == []
    return json.dumps(v, indent=2) + "\n"


def git(d, *a): return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()


def mkrepo(tmp, changes):
    d = pathlib.Path(tmp).joinpath("repo"); d.mkdir(exist_ok=True)
    git(d, "init", "-q"); d.joinpath("a.txt").write_text("1\n"); git(d, "add", "a.txt"); git(d, "commit", "-qm", "1")
    base = git(d, "rev-parse", "HEAD")
    for name, content in changes.items():
        d.joinpath(name).parent.mkdir(parents=True, exist_ok=True); d.joinpath(name).write_text(content); git(d, "add", name)
    if changes: git(d, "commit", "-qm", "2")
    return d, base


def attdir(repo, files):
    d = pathlib.Path(repo).joinpath("audit", "reviews"); d.mkdir(parents=True, exist_ok=True)
    for n, t in files.items(): d.joinpath(n).write_text(t)
    return d


def build(tmp, repo, base, cap=None, env=None, review="# review ctx\nbody\n", prior="No prior.\n", name="o"):
    d = pathlib.Path(tmp); d.joinpath("rc.md").write_text(review); d.joinpath("pr.md").write_text(prior)
    e = {k: v for k, v in os.environ.items() if k != "SM_CONTEXT_MAX_BYTES"}; e.update(env or {})
    args = ["build", "--review-context", d / "rc.md", "--prior-md", d / "pr.md", "--test-status", "pass", "--base-sha", base, "--repo", repo,
            "--jira-key", KEY, "--out", d / f"{name}.md", "--notice-out", d / f"{name}-notice.md"]
    if cap is not None: args += ["--max-bytes", cap]
    r = run("build-supervisor-context.py", *args, env=e)
    return r, d / f"{name}.md", d / f"{name}-notice.md"


def text(p): return pathlib.Path(p).read_text(encoding="utf-8")


def forty_six(repo, matching_old=True):
    files = {f"proj-{i}--t{i}.json": att(f"OTHR-{i}", f"t{i}", size=2800 + (i * 7) % 350, reviewed_at=f"2026-01-{1 + i % 28:02d}T00:00:00Z") for i in range(45)}
    files["proj-1--mine.json"] = att(KEY, "mine", reviewed_at="2019-01-01T00:00:00Z", marker=MARK_FULL)
    return attdir(repo, files), files


def test_46_attestations_stay_under_cap_and_old_behaviour_overflowed(tmp_path):
    repo, base = mkrepo(tmp_path, {"f.py": "print(1)\n"})
    adir, files = forty_six(repo)
    total = sum(len(t.encode()) for t in files.values())
    assert 125000 < total < 150000 and 44 * 2800 < total
    old = sum(len(t.encode()) + len(str(adir / n)) + 1 for n, t in files.items())   # old: `find -print -exec cat` of every file
    assert old > 131072
    r, out, notice = build(tmp_path, repo, base)
    assert r.returncode == 0, r.stderr
    ctx = text(out)
    assert len(ctx.encode()) <= 120000 and len(ctx.encode()) < total / 5
    assert ctx.count(MARK_FULL) == 1 and MARK_OTHER not in ctx          # matching (even though oldest) in full, others never in full
    index = [l for l in ctx.splitlines() if l.startswith("- OTHR-") or l.startswith("- t")]
    assert len(index) == 3 and "... and 42 more attestations omitted" in ctx
    assert "bytes=" in r.stdout and MARK_FULL not in r.stdout and "print(1)" not in r.stdout   # counts only


def test_index_is_the_three_most_recent_by_timestamp(tmp_path):
    repo, base = mkrepo(tmp_path, {})
    attdir(repo, {f"z{i}.json": att(f"OTHR-{i}", f"t{i}", reviewed_at=f"2026-0{i}-01T00:00:00Z") for i in range(1, 7)})
    r, out, _ = build(tmp_path, repo, base); ctx = text(out)
    assert [f"OTHR-{i}" in ctx for i in range(1, 7)] == [False, False, False, True, True, True] and "and 3 more attestations omitted" in ctx
    assert ctx.index("OTHR-6") < ctx.index("OTHR-5") < ctx.index("OTHR-4")


def test_sections_order_and_only_audit_reviews_read(tmp_path):
    repo, base = mkrepo(tmp_path, {"f.py": "print(1)\n"})
    attdir(repo, {"m.json": att(KEY, "m", marker=MARK_FULL)})
    for sub in ("flow", "decision"):
        repo.joinpath("audit", sub).mkdir(parents=True); repo.joinpath("audit", sub, "x.json").write_text('{"secret": "FLOW-DECISION-MARK"}')
    repo.joinpath("audit", "decisions.jsonl").write_text("FLOW-DECISION-MARK\n")
    r, out, notice = build(tmp_path, repo, base); ctx = text(out)
    order = ["# Grounded PR review context", "# review ctx", "## Deterministic checks", "## Prior trusted review state", "## Changed paths",
             "## Relevant audit attestations", MARK_FULL, "## Current diff"]
    pos = [ctx.index(x) for x in order]
    assert pos == sorted(pos) and "FLOW-DECISION-MARK" not in ctx and "CONTEXT NOTICE" not in ctx and text(notice) == ""
    assert ctx.endswith("+print(1)\n")


def test_deterministic_byte_identical(tmp_path):
    repo, base = mkrepo(tmp_path, {"b.py": "x\n" * 30000, "c.py": "y\n"})
    forty_six(repo)
    outs = []
    for n in ("a", "b"):
        r, out, notice = build(tmp_path, repo, base, cap=30000, name=n); assert r.returncode == 0
        outs.append((out.read_bytes(), notice.read_bytes(), r.stdout))
    assert outs[0] == outs[1]


def test_oversize_diff_is_reported_never_silent(tmp_path):
    files = {"big1.py": "a\n" * 30000, "small.py": "s = 1\n", "big2.py": "b\n" * 30000, "lock.lock": "L\n" * 99999}
    repo, base = mkrepo(tmp_path, files)
    r, out, notice = build(tmp_path, repo, base, cap=30000)
    assert r.returncode == 0, r.stderr
    ctx, note = text(out), text(notice)
    assert len(ctx.encode()) <= 30000 and "## CONTEXT NOTICE" in ctx and "big1.py" in note and "big2.py" in note
    assert "diff --git a/small.py" in ctx and "L\nL\n" not in ctx           # fits -> included; lockfile body stays excluded
    for name in ("big1.py", "small.py", "big2.py"):                          # every file: shown in full OR named in the notice
        assert f"diff --git a/{name} b/{name}" in ctx or name in note
    assert "omitted" in note and "bytes total" in note and ctx.index("## CONTEXT NOTICE") < ctx.index("## Current diff")
    assert "diff --git a/big1.py" not in ctx and "a\na\na\n" not in ctx          # cut only at file boundaries, no partial hunks
    assert "lock.lock" in ctx.split("## Current diff")[0]                      # still listed under Changed paths


def test_diff_alone_exceeds_cap_is_stated(tmp_path):
    repo, base = mkrepo(tmp_path, {"big.py": "a\n" * 40000})
    r, out, notice = build(tmp_path, repo, base, cap=20000)
    assert "the diff alone" in text(notice) and "big.py" in text(notice) and "diff --git" not in text(out) and len(text(out).encode()) <= 20000


def test_notice_reaches_the_pr_comment(tmp_path):
    repo, base = mkrepo(tmp_path, {"big.py": "a\n" * 40000, "x.py": "<!-- evil\n"})
    r, out, notice = build(tmp_path, repo, base, cap=20000)
    comment = render(tmp_path, report(tmp_path, "pass"), "--notice", notice).read_text()
    assert "### Context notice" in comment and "big.py" in comment
    n2 = tmp_path / "n2.md"; n2.write_text("- cut <!-- payload\n")
    c2 = render(tmp_path, report(tmp_path, "pass"), "--notice", n2, name="c2.md").read_text()
    assert "&lt;!-- payload" in c2 and c2.count("<!-- secondmate-review-state") == 1
    empty = tmp_path / "e.md"; empty.write_text("")
    assert "Context notice" not in render(tmp_path, report(tmp_path, "pass"), "--notice", empty, name="c3.md").read_text()
    assert "Context notice" not in render(tmp_path, report(tmp_path, "pass"), "--notice", tmp_path / "missing.md", name="c4.md").read_text()


def test_invalid_attestations_never_full(tmp_path):
    repo, base = mkrepo(tmp_path, {})
    bad = json.loads(att(KEY, "bad", marker=MARK_FULL)); bad["schema_version"] = 2
    sha = json.loads(att(KEY, "sha", marker=MARK_FULL)); sha["checked_sha"] = "zz"
    attdir(repo, {"bad.json": json.dumps(bad), "sha.json": json.dumps(sha), "corrupt.json": "{not json", "list.json": "[1,2]",
                  "other-bad.json": json.dumps(dict(bad, jira_key="OTHR-9")), "good.json": att(KEY, "good", marker=MARK_FULL + "-GOOD")})
    r, out, _ = build(tmp_path, repo, base); ctx = text(out)
    assert r.returncode == 0, r.stderr
    assert ctx.count(MARK_FULL + "-GOOD") == 1 and ctx.count(MARK_FULL) == 1 + 0   # only the valid matching one, in full
    assert ctx.count("INVALID") == 5 and "- INVALID bad.json (jira_key PROJ-1)" in ctx and "- INVALID corrupt.json" in ctx


def test_cap_env_override_flag_wins_and_nonsense_rejected(tmp_path):
    repo, base = mkrepo(tmp_path, {"big.py": "a\n" * 30000})
    r, out, _ = build(tmp_path, repo, base, env={"SM_CONTEXT_MAX_BYTES": "9000"}); assert r.returncode == 0
    assert len(out.read_bytes()) <= 9000 and "cap=9000" in r.stdout
    r, out, _ = build(tmp_path, repo, base, cap=50000, env={"SM_CONTEXT_MAX_BYTES": "9000"}); assert "cap=50000" in r.stdout
    for bad in ("abc", "-5", "0", "100", "99999999999", "1e5", ""):
        r, *_ = build(tmp_path, repo, base, cap=bad)
        assert r.returncode == 2 and "ERROR:" in r.stderr, bad
    r, *_ = build(tmp_path, repo, base, env={"SM_CONTEXT_MAX_BYTES": "nonsense"}); assert r.returncode == 2 and "ERROR:" in r.stderr
    r, *_ = build(tmp_path, repo, "--evil", cap=20000); assert r.returncode == 2


def test_non_diff_truncation_priority(tmp_path):
    repo, base = mkrepo(tmp_path, {})
    forty_six(repo)
    r, out, _ = build(tmp_path, repo, base, cap=200000)
    nodiff = len(out.read_bytes()) - len(DIFF_LINE)
    # just over the cap: the lowest-priority piece (other-attestation index) goes first, bodies survive
    r, out, notice = build(tmp_path, repo, base, cap=nodiff + B.RESERVE - 1, name="a")
    ctx, note = text(out), text(notice)
    assert "other-attestation index omitted (45 attestations)" in note and "full attestation bodies omitted" not in note
    assert MARK_FULL in ctx and "OTHR-" not in ctx.split("## Current diff")[0].split("## Relevant audit attestations")[1]
    # tiny cap: index, then bodies, then paths/unchanged are cut, in that order, every cut announced
    review = "# ctx\nAlready read, unchanged:\n" + "".join(f"- {i} by someone\n" for i in range(400))
    x = tmp_path / "x"; x.mkdir()
    repo2, base2 = mkrepo(x, {f"dir/file-{i:03d}-{'n' * 40}.py": "1\n" for i in range(250)})
    forty_six(repo2)
    r, out, notice = build(tmp_path, repo2, base2, cap=B.MIN_MAX, review=review, name="b"); assert r.returncode == 0, r.stderr
    note = text(notice); order = ["other-attestation index omitted", "full attestation bodies omitted", "changed-path list cut", "unchanged-comment listings omitted"]
    pos = [note.find(x) for x in order]
    assert all(p >= 0 for p in pos[:3]) and pos[:3] == sorted(pos[:3]), note
    ctx = text(out)
    assert "more paths" in ctx and MARK_FULL not in ctx and len(ctx.encode()) <= B.MIN_MAX


def test_unchanged_listing_cut_is_announced(tmp_path):
    repo, base = mkrepo(tmp_path, {})
    review = "# ctx\n\n## PR comments\nAlready read, unchanged:\n" + "".join(f"- {i} by someone-long-name\n" for i in range(600)) + "\n## Jira comments\ntail\n"
    r, out, notice = build(tmp_path, repo, base, cap=B.MIN_MAX, review=review)
    assert "unchanged-comment listings omitted" in text(notice) and "by someone-long-name" not in text(out) and "## Jira comments" in text(out)


def test_selfcheck():
    r = run("build-supervisor-context.py", "selfcheck"); assert r.returncode == 0 and "selfcheck OK" in r.stdout


def test_shell_and_workflow_wiring():
    sh = ROOT.joinpath("bin", "run-supervised-review.sh").read_text()
    assert "build-supervisor-context.py" in sh and "-exec cat" not in sh and "audit/reviews" not in sh.replace("audit/reviews/*.json is read", "")
    runner = "\n".join(l for l in sh.split("run_supervisor() {")[1].split("\n}")[0].splitlines() if not l.lstrip().startswith("#"))
    assert '--append-system-prompt "$context_file"' in runner and "$(cat" not in runner   # file path, never inlined into argv
    wf = ROOT.joinpath(".github", "workflows", "reusable-review.yml").read_text()
    assert '--notice "$RUNNER_TEMP/context-notice.md"' in wf and wf.count("JIRA_KEY: ${{ steps.context.outputs.jira_key }}") >= 3
