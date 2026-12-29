import json, os, pathlib
import pytest
from conftest import ROOT, load, run, report, render, write_json
from ctx_helpers import att, build, git, mkrepo, text, KEY, MARK_FULL, MARK_OTHER

B = load("build-supervisor-context")
SEP_LINE = "\n## Current diff (lockfile contents omitted)\n"


def reviews(files): return {f"audit/reviews/{n}": t for n, t in files.items()}


def forty_six():
    files = {f"o{i}.json": att(f"OTHR-{i}", f"t{i}", size=2800 + (i * 7) % 350, reviewed_at=f"2026-01-{1 + i % 28:02d}T00:00:00Z") for i in range(45)}
    files["mine.json"] = att(KEY, "mine", reviewed_at="2019-01-01T00:00:00Z", marker=MARK_FULL)
    return files


def test_46_attestations_under_the_token_cap_and_unbounded_concatenation_exceeds_it(tmp_path):
    files = forty_six()
    repo, base = mkrepo(tmp_path, {"f.py": "print(1)\n"}, reviews(files))
    total = sum(len(t.encode()) for t in files.values())
    assert 125000 < total < 150000
    r, out, notice = build(tmp_path, repo, base, cap_tokens=3000)                       # the minimum cap: 3000 tokens = 9000 bytes
    assert r.returncode == 0, r.stderr
    cap = 3000 * 3
    assert total > cap                       # unbounded concatenation of every attestation would exceed the token cap many times over
    ctx = text(out)
    assert len(ctx.encode()) <= cap and "tokens_est=" in r.stdout and f"cap={cap}" in r.stdout and "cap_tokens=3000" in r.stdout
    assert MARK_OTHER not in ctx                                                          # others are never in full here
    r, out, notice = build(tmp_path, repo, base, name="d")                              # default cap: matching in FULL (old), index lists ALL 45 others
    ctx = text(out)
    assert ctx.count(MARK_FULL) == 1 and MARK_OTHER not in ctx and "cap=1050000" in r.stdout
    index = [l for l in ctx.splitlines() if l.startswith("- t")]
    assert len(index) == 45 and "more attestations omitted" not in ctx and text(notice) == ""


def test_index_lists_all_remaining_attestations_with_fields(tmp_path):
    repo, base = mkrepo(tmp_path, {}, reviews({f"z{i}.json": att(f"OTHR-{i}", f"t{i}", checked=f"{i:x}" * 40) for i in range(1, 7)}))
    r, out, _ = build(tmp_path, repo, base); ctx = text(out)
    for i in range(1, 7): assert f"- t{i} OTHR-{i} pass {i:x}" + f"{i:x}" * 11 in ctx        # task, key, verdict, checked_sha[:12]
    assert "[ctx:attestation:" not in ctx


def test_section_order_base_tree_only_labels(tmp_path):
    base_files = {**reviews({"m.json": att(KEY, "m", marker=MARK_FULL)}), "audit/flow/x.json": '{"s": "FLOW-DECISION-MARK"}',
                  "audit/decision/x.json": '{"s": "FLOW-DECISION-MARK"}', "audit/decisions.jsonl": "FLOW-DECISION-MARK\n"}
    repo, base = mkrepo(tmp_path, {"f.py": "print(1)\n"}, base_files)
    r, out, notice = build(tmp_path, repo, base, review="# Review context — UNTRUSTED\nHEAD\n"); ctx = text(out)
    order = ["# Grounded PR review context", "# Review context", "## Deterministic checks", "## Prior trusted review state", "## Changed paths",
             "## Relevant audit attestations", "### [ctx:attestation:m] source=attestation author=m date=2026-01-01T00:00:00Z", MARK_FULL, "## Current diff"]
    pos = [ctx.index(x) for x in order]
    assert pos == sorted(pos) and "FLOW-DECISION-MARK" not in ctx and "CONTEXT NOTICE" not in ctx and text(notice) == "" and ctx.endswith("+print(1)\n")


def test_deterministic_byte_identical(tmp_path):
    repo, base = mkrepo(tmp_path, {"b.py": "x\n" * 30000, "c.py": "y\n"}, reviews(forty_six()))
    outs = []
    for n in ("a", "b"):
        r, out, notice = build(tmp_path, repo, base, max_bytes=30000, name=n); assert r.returncode == 0, r.stderr
        outs.append((out.read_bytes(), notice.read_bytes(), r.stdout, (tmp_path / f"{n}-report.json").read_bytes()))
    assert outs[0] == outs[1]


def test_oversize_diff_is_reported_never_silent(tmp_path):
    files = {"big1.py": "a\n" * 30000, "small.py": "s = 1\n", "big2.py": "b\n" * 30000, "lock.lock": "L\n" * 99999}
    repo, base = mkrepo(tmp_path, files)
    r, out, notice = build(tmp_path, repo, base, max_bytes=30000)
    assert r.returncode == 0, r.stderr
    ctx, note = text(out), text(notice)
    assert len(ctx.encode()) <= 30000 and "## CONTEXT NOTICE" in ctx and "big1.py" in note and "big2.py" in note
    assert "diff --git a/small.py" in ctx and "L\nL\n" not in ctx          # fits -> included; lockfile body stays excluded
    for name in ("big1.py", "small.py", "big2.py"):                          # every file: shown in full OR named in the notice
        assert f"diff --git a/{name} b/{name}" in ctx or name in note
    assert "bytes total" in note and ctx.index("## CONTEXT NOTICE") < ctx.index("## Current diff")
    assert "a\na\na\n" not in ctx                                            # cut only at file boundaries, no partial hunks
    assert "lock.lock" in ctx.split("## Current diff")[0]                  # still listed under Changed paths


def test_diff_alone_exceeds_cap_is_stated_and_fills_what_fits(tmp_path):
    repo, base = mkrepo(tmp_path, {f"s{i}.py": "a\n" * 1500 for i in range(8)} | {"huge.py": "b\n" * 60000})
    r, out, notice = build(tmp_path, repo, base, max_bytes=20000)
    ctx, note = text(out), text(notice)
    assert "the diff alone" in note and "huge.py" in note and len(ctx.encode()) <= 20000
    assert 2 <= ctx.count("diff --git") < 8                                  # "as much as fits, file by file"
    assert "diff:" in note and "bytes included" in note


def test_diff_has_priority_over_everything_else(tmp_path):
    repo, base = mkrepo(tmp_path, {"d.py": "".join(f"row {i}\n" for i in range(600))}, reviews({"m.json": att(KEY, "m", marker=MARK_FULL)}))
    review = "# head\n" + "HEAD-LINE\n" * 2000
    r, out, notice = build(tmp_path, repo, base, max_bytes=12000, review=review, prior="PRIOR\n" * 1000)
    ctx, note = text(out), text(notice)
    assert "diff --git a/d.py" in ctx and "row 599" in ctx                     # the full diff survived...
    assert "review-context truncated" in note and "matching attestations omitted: 1 item(s): m.json" in note and "prior state truncated" in note   # ...at the expense of the rest


def test_notice_reaches_the_pr_comment(tmp_path):
    repo, base = mkrepo(tmp_path, {"big.py": "a\n" * 40000, "x.py": "<!-- evil\n"})
    r, out, notice = build(tmp_path, repo, base, max_bytes=20000)
    comment = render(tmp_path, report(tmp_path, "pass"), "--notice", notice).read_text()
    assert "### Context notice" in comment and "big.py" in comment
    n2 = tmp_path / "n2.md"; n2.write_text("- cut <!-- payload\n")
    c2 = render(tmp_path, report(tmp_path, "pass"), "--notice", n2, name="c2.md").read_text()
    assert "&lt;!-- payload" in c2 and c2.count("<!-- secondmate-review-state") == 1
    empty = tmp_path / "e.md"; empty.write_text("")
    assert "Context notice" not in render(tmp_path, report(tmp_path, "pass"), "--notice", empty, name="c3.md").read_text()
    assert "Context notice" not in render(tmp_path, report(tmp_path, "pass"), "--notice", tmp_path / "missing.md", name="c4.md").read_text()


def test_invalid_attestations_never_full(tmp_path):
    bad = json.loads(att(KEY, "bad", marker=MARK_FULL)); bad["schema_version"] = 2
    sha = json.loads(att(KEY, "sha", marker=MARK_FULL)); sha["checked_sha"] = "zz"
    repo, base = mkrepo(tmp_path, {}, reviews({"bad.json": json.dumps(bad), "sha.json": json.dumps(sha), "corrupt.json": "{not json", "list.json": "[1,2]",
                                              "other-bad.json": json.dumps(dict(bad, jira_key="OTHR-9")), "good.json": att(KEY, "good", marker=MARK_FULL + "-GOOD")}))
    r, out, _ = build(tmp_path, repo, base); ctx = text(out)
    assert r.returncode == 0, r.stderr
    assert ctx.count(MARK_FULL + "-GOOD") == 1 and ctx.count(MARK_FULL) == 1       # only the valid matching one, in full
    assert ctx.count("- INVALID") == 5 and "- INVALID bad.json (jira_key PROJ-1)" in ctx and "- INVALID corrupt.json" in ctx


def test_token_cap_defaults_precedence_and_range(tmp_path):
    repo, base = mkrepo(tmp_path, {"big.py": "a\n" * 30000})
    r, *_ = build(tmp_path, repo, base); assert "cap=1050000" in r.stdout and "cap_tokens=350000" in r.stdout
    r, out, _ = build(tmp_path, repo, base, env={"SM_CONTEXT_MAX_TOKENS": "3500"}); assert "cap=10500" in r.stdout and len(out.read_bytes()) <= 10500
    r, *_ = build(tmp_path, repo, base, cap_tokens=5000, env={"SM_CONTEXT_MAX_TOKENS": "3500"}); assert "cap=15000" in r.stdout        # flag wins over env
    for bad in ("abc", "-5", "0", "2999", "800001", "1e5", "", "3000.5"):
        r, *_ = build(tmp_path, repo, base, cap_tokens=bad)
        assert r.returncode == 2 and "ERROR:" in r.stderr, bad
    for env in ("nonsense", "10", "9999999"):
        r, *_ = build(tmp_path, repo, base, env={"SM_CONTEXT_MAX_TOKENS": env}); assert r.returncode == 2 and "ERROR:" in r.stderr, env
    for ok in ("3000", "800000"):
        assert build(tmp_path, repo, base, cap_tokens=ok)[0].returncode == 0
    r, *_ = build(tmp_path, repo, "--evil", cap_tokens=5000); assert r.returncode == 2
    r, *_ = build(tmp_path, repo, base, env={"SM_CONTEXT_MAX_BYTES": "9000"}); assert "cap=1050000" in r.stdout          # the old bytes env is gone


def test_token_estimate_math():
    assert [B.est_tokens(n) for n in (0, 1, 2, 3, 4, 9000, 9001)] == [0, 1, 1, 1, 2, 3000, 3001]
    assert B.cap_bytes(None, None) == 1050000 and B.cap_bytes("3000", None) == 9000 and B.cap_bytes(None, "8192") == 8192


# ---- priority order under a shrinking cap -------------------------------------------------------------------------

def priority_world(tmp_path):
    S = lambda marker, n: marker + " " + "w" * n
    head = "# Review context — UNTRUSTED\n## Jira K\n\n### [ctx:jira-description] source=jira-description author=x date=y\n" + "".join(f"> HEAD {i} {'w' * 90}\n" for i in range(30)) + "> HEAD-END\n"
    comments = ("\n## PR comments\ncounts: new=1\n\n### [ctx:pr-comment:5] source=pr-comment author=alice date=d — NEW\n" +
                "".join(f"> COMMENT {i} {'w' * 90}\n" for i in range(30)) + "> COMMENT-END\n\nAlready read, unchanged:\n" +
                "".join(f"- {1000 + i} by someone-with-a-long-name-{i:03d}\n" for i in range(70)) + "UNCH-END-MARK\n")
    review = head + comments
    prior = "".join(f"PRIOR {i} {'w' * 90}\n" for i in range(30)) + "PRIOR-END\n"
    base_files = reviews({"m.json": att(KEY, "m", size=3000, marker=MARK_FULL),
                          "ovl.json": att("OTHR-1", "ovl", size=3200, marker="OVL-BODY", findings=["src/area/x.py:3 something"]),
                          **{f"i{i:02d}.json": att(f"OTHR-{i}", f"idx{i:02d}", size=900) for i in range(40)}})
    changes = {"src/area/y.py": "".join(f"line {i}\n" for i in range(220)), **{f"locks/{'n' * 45}-{i:02d}.lock": "x\n" for i in range(60)}}
    repo, base = mkrepo(tmp_path, changes, base_files)
    return repo, base, review, prior


def test_priority_order_each_cut_is_announced(tmp_path):
    repo, base, review, prior = priority_world(tmp_path)
    r, out, notice = build(tmp_path, repo, base, max_bytes=2_000_000, review=review, prior=prior)
    full = text(out)
    marks = ["diff --git a/src/area/y.py", "HEAD-END", "PRIOR-END", MARK_FULL, "COMMENT-END", "OVL-BODY", "-59.lock", "idx39 OTHR-39", "UNCH-END-MARK"]
    assert all(m in full for m in marks) and text(notice) == ""
    seen = []
    for cap in range(8192, len(full.encode()), 700):
        r, out, notice = build(tmp_path, repo, base, max_bytes=cap, review=review, prior=prior, name="s")
        ctx, note = text(out), text(notice)
        assert len(ctx.encode()) <= cap, cap
        present = [m in ctx for m in marks]
        if cap > 8192 and not all(present): assert "## CONTEXT NOTICE" in ctx and note.strip(), cap
        assert present == sorted(present, reverse=True), (cap, present)                       # lower priority is ALWAYS cut before higher
        for ok, what in zip(present, ["y.py", "review-context truncated", "prior state truncated", "m.json", "ctx:pr-comment:5", "ovl.json",
                                      "changed paths omitted", "attestation index entries omitted", "unchanged-comment listings omitted"]):
            if not ok: assert what in note or (what == "y.py" and "diff:" in note), (cap, what, note)
        seen.append(tuple(present))
    assert len(set(seen)) >= 6          # the scan really crossed several priority boundaries


def test_overlap_selection(tmp_path):
    f = lambda i, *finds, **k: att(f"OTHR-{i}", f"ovl{i}", marker=f"OVL-BODY-{i}", findings=finds, size=1500, **k)
    base_files = reviews({"exact.json": f(1, "src/a/x.py:10 bug"), "sibling.json": f(2, "see src/a/other.py line", "src/a/z.py"), "none.json": f(3, "lib/far/away.py:1"),
                          "deep.json": f(4, "a/b/c/d/x.py:1"), "diag.json": att("OTHR-5", "ovl5", marker="OVL-BODY-5", size=1500, diagnostic="touches src/a/x.py"),
                          "shallow.json": f(6, "src/a/b/c/x.py:1"), "inv.json": json.dumps({**json.loads(f(7, "src/a/x.py:1")), "schema_version": 9}),
                          "bare.json": f(8, "x.py:3 and e.g. foo")})
    repo, base = mkrepo(tmp_path, {"src/a/x.py": "1\n", "a/b/c/d/y.py": "1\n", "src/a/b/c/y.py": "1\n"}, base_files)
    r, out, _ = build(tmp_path, repo, base); ctx = text(out)
    assert r.returncode == 0, r.stderr
    assert all(f"OVL-BODY-{i}" in ctx for i in (1, 2, 5))                         # exact path (findings, diagnostic) and same-directory sibling: full
    assert "OVL-BODY-4" not in ctx and "OVL-BODY-3" not in ctx and "OVL-BODY-8" not in ctx   # deep sibling dir (>3 components), unrelated, bare token: index only
    assert "- ovl3 OTHR-3 pass" in ctx and "- ovl4 OTHR-4 pass" in ctx and "- INVALID inv.json" in ctx   # index only / INVALID, never full for invalid
    assert ctx.count("[ctx:attestation:ovl") == 3                                  # exactly the three overlapping ones, in full


def test_overlap_order_most_recent_first_ties_by_name(tmp_path):
    mk = lambda i, when: att(f"OTHR-{i}", f"o{i}", marker=f"OVL-{i}", findings=["src/a/x.py:1"], size=1200, reviewed_at=when)
    repo, base = mkrepo(tmp_path, {"src/a/x.py": "1\n"}, reviews({"b.json": mk(1, "2026-02-01T00:00:00Z"), "a.json": mk(2, "2026-02-01T00:00:00Z"),
                                                               "c.json": mk(3, "2026-03-01T00:00:00Z"), "d.json": mk(4, "2025-01-01T00:00:00Z")}))
    r, out, _ = build(tmp_path, repo, base); ctx = text(out)
    assert ctx.index("OVL-3") < ctx.index("OVL-2") < ctx.index("OVL-1") < ctx.index("OVL-4")      # newest first; tie a.json before b.json


def test_matching_attestation_full_even_without_overlap_and_when_old(tmp_path):
    repo, base = mkrepo(tmp_path, {"zz/other.py": "1\n"}, reviews({"m.json": att(KEY, "m", marker=MARK_FULL, reviewed_at="2001-01-01T00:00:00Z", findings=["unrelated/dir/q.py:1"])}))
    assert MARK_FULL in text(build(tmp_path, repo, base)[1])


def test_labels_present_and_stable(tmp_path):
    repo, base = mkrepo(tmp_path, {"src/a/x.py": "1\n"}, reviews({"m.json": att(KEY, "m", marker=MARK_FULL), "o.json": att("OTHR-1", "o", findings=["src/a/x.py:1"])}))
    outs = [text(build(tmp_path, repo, base, name=n)[1]) for n in ("a", "b")]
    assert outs[0] == outs[1]
    for task in ("m", "o"): assert f"### [ctx:attestation:{task}] source=attestation author=m date=2026-01-01T00:00:00Z" in outs[0]


def test_integration_with_the_real_review_context_builder(tmp_path):
    """The splitter must understand what pr-review-context.py really writes (comment blocks, unchanged listing)."""
    from test_pr_review_context import build as ctx_build, gh
    out, rc, cur, _ = ctx_build(tmp_path, [gh(1, body="one"), gh(2, body="two")], name="a")
    out2, rc2, _, _ = ctx_build(tmp_path, [gh(1, body="one"), gh(2, body="two"), gh(3, body="three-NEW")], prior={"context_cursor": cur}, name="b")
    repo, base = mkrepo(tmp_path, {"f.py": "1\n"})
    for cap in (None, 9000):
        r, o, notice = build(tmp_path, repo, base, review=rc2, max_bytes=cap, name="x")
        ctx = text(o); assert "[ctx:pr-comment:3]" in ctx and "three-NEW" in ctx and "Already read, unchanged:" in ctx and "- 1 by alice" in ctx
    r, o, notice = build(tmp_path, repo, base, review=rc2 + "> " + "q" * 20000 + "\n", max_bytes=8192, name="y")
    assert len(text(o).encode()) <= 8192


def test_report_json_has_counts_and_ids_only(tmp_path):
    repo, base = mkrepo(tmp_path, {"f.py": "SECRET-DIFF-BODY\n"}, reviews({"m.json": att(KEY, "m", marker=MARK_FULL), "o.json": att("OTHR-1", "o")}))
    r, out, _ = build(tmp_path, repo, base)
    rep = json.loads(text(tmp_path / "o-report.json"))
    assert rep["attestations"]["full"] == 1 and rep["attestations"]["index"] == 1 and rep["diff"]["total_bytes"] == rep["diff"]["included_bytes"] > 0
    blob = json.dumps(rep); assert "SECRET-DIFF-BODY" not in blob and MARK_FULL not in blob and "ctx:attestation:m" in blob


def test_selfcheck():
    r = run("build-supervisor-context.py", "selfcheck"); assert r.returncode == 0 and "selfcheck OK" in r.stdout


def test_shell_and_workflow_wiring():
    sh = ROOT.joinpath("bin", "run-supervised-review.sh").read_text()
    assert "build-supervisor-context.py" in sh and "-exec cat" not in sh and "audit/reviews" not in sh
    assert "--review-report" in sh and "--report-out" in sh and "EVIDENCE RULE" in sh
    runner = "\n".join(l for l in sh.split("run_supervisor() {")[1].split("\n}")[0].splitlines() if not l.lstrip().startswith("#"))
    assert '--append-system-prompt "$context_file"' in runner and "$(cat" not in runner   # file path, never inlined into argv
    wf = ROOT.joinpath(".github", "workflows", "reusable-review.yml").read_text()
    assert '--notice "$RUNNER_TEMP/context-notice.md"' in wf and '--context-report "$RUNNER_TEMP/context-report.json"' in wf
    assert '--out-report "$RUNNER_TEMP/review-context-report.json"' in wf and wf.count("JIRA_KEY: ${{ steps.context.outputs.jira_key }}") >= 3
    assert "ctx:" in ROOT.joinpath("bin", "supervisor-prompt.md").read_text() and "EVIDENCE RULE" in ROOT.joinpath("bin", "supervisor-prompt.md").read_text()


def test_cochange_partner_attestation_promoted_from_base_history(tmp_path):
    repo = tmp_path / "co_repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    # 3 base commits co-changing alpha/writer.py and omega/reader.py (distinct directories -> only cochange links them!)
    for idx in range(3):
        (repo / "alpha").mkdir(exist_ok=True)
        (repo / "omega").mkdir(exist_ok=True)
        (repo / "alpha" / "writer.py").write_text(f"V = {idx}\n", encoding="utf-8")
        (repo / "omega" / "reader.py").write_text(f"R = {idx}\n", encoding="utf-8")
        git(repo, "add", "alpha/writer.py", "omega/reader.py")
        git(repo, "commit", "-qm", f"co-{idx}")
    # Add base attestations: partner_att references omega/reader.py:1; unrelated_att references gamma/other.py:1
    (repo / "audit" / "reviews").mkdir(parents=True)
    (repo / "audit" / "reviews" / "partner.json").write_text(
        att("OTHR-9", "partner-task", marker="PARTNER-COCHANGE-FULL", findings=["omega/reader.py:1 schema contract"]),
        encoding="utf-8",
    )
    (repo / "audit" / "reviews" / "unrel.json").write_text(
        att("OTHR-8", "unrel-task", marker="UNREL-BODY", findings=["gamma/other.py:1 unrelated"]),
        encoding="utf-8",
    )
    git(repo, "add", "audit/reviews")
    git(repo, "commit", "-qm", "add-base-attestations")
    base = git(repo, "rev-parse", "HEAD")

    # PR commit modifies ONLY alpha/writer.py
    (repo / "alpha" / "writer.py").write_text("V = 99\n", encoding="utf-8")
    git(repo, "add", "alpha/writer.py")
    git(repo, "commit", "-qm", "pr-change")

    r, out, _ = build(tmp_path, repo, base, name="co")
    assert r.returncode == 0, r.stderr
    ctx = text(out)
    rep = json.loads(text(tmp_path / "co-report.json"))
    assert "PARTNER-COCHANGE-FULL" in ctx
    assert "UNREL-BODY" not in ctx
    assert "omega/reader.py" in rep["cochange_partners"]
