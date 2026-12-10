import json
import pytest
from conftest import load, run, report, render, write_json
from test_pr_review_context import build as ctx_build, gh

S = load("pr-review-state")


def comment(tmp_path, findings, *extra, name="c.md", strict="fail"):
    return render(tmp_path, report(tmp_path, "fail", findings), *extra, name=name, strict=strict)


# ---- citation rule ---------------------------------------------------------------------------------------------

def test_uncited_finding_is_flagged_but_still_listed_and_blocking(tmp_path):
    findings = ["bin/x.py:12 real issue", "vague concern with no evidence", "contradicts [ctx:pr-comment:5], the author agreed",
                "times out at 10:30 against http://host:8080 only", "see [ctx:] and [ctx:X] and ctx:pr-comment:5 and x.py:abc"]
    vout = tmp_path / "v.txt"
    resolving = write_json(tmp_path / "res.json", {"delivered_ids": ["ctx:pr-comment:5"], "changed_paths": ["bin/x.py"]})   # (citations only count when they resolve)
    c = comment(tmp_path, findings, "--verdict-out", vout, "--context-report", resolving).read_text(); st = S.parse_state(c)
    ids = {f: S.finding_id("PROJ-1", f) for f in findings}
    assert st["ungrounded_finding_ids"] == sorted([ids[findings[1]], ids[findings[3]], ids[findings[4]]])
    for f in findings: assert f"`{ids[f]}`" in c and f in c                                   # nothing is ever dropped
    assert c.count("⚠️ ungrounded") == 3 and f"`{ids[findings[0]]}` —" in c and f"`{ids[findings[2]]}` —" in c
    assert {x["id"] for x in st["open_findings"]} == set(ids.values()) and vout.read_text().strip() == "fail" and st["verdict"] == "fail"


def test_citation_forms_accepted():
    P = S.PATHLINE; Cx = S.CTX
    for ok in ("a/b.py:10", "./Makefile:3", "x.py:3", "src/x.ts:12,15", "(see lib/a-b_c.rb:7)", "path with dir/f.go:1."): assert P.search(ok), ok
    for bad in ("10:30", "12:5", "host:8080", "http://host:8080/x", "Makefile:3", "x:abc", "no colon here"): assert not P.search(bad), bad
    for ok in ("[ctx:pr-description]", "[ctx:jira-ac]", "[ctx:pr-comment:123]", "[ctx:jira-comment:abc-1]", "[ctx:attestation:T-1.a]", "[ctx:prior-state]"): assert Cx.search(ok), ok
    for bad in ("[ctx:]", "[ctx:X]", "ctx:pr-comment:5", "[ctx pr-comment]"): assert not Cx.search(bad), bad


def test_ungrounded_ids_survive_state_validation_and_junk_is_dropped():
    base = {"schema_version": 1, "repository": "o/r", "pr_number": 5, "review_version": 1, "head_sha": "a" * 40, "reviewed_at": "t", "open_findings": []}
    assert S.sanitize({**base, "ungrounded_finding_ids": ["F-" + "a" * 12]})["ungrounded_finding_ids"] == ["F-" + "a" * 12]
    assert "ungrounded_finding_ids" not in S.sanitize({**base, "ungrounded_finding_ids": [1, {"x": 1}]})


# ---- "### Context used" ------------------------------------------------------------------------------------------

REPORT = {"v": 1, "pr_description": {"id": "ctx:pr-description", "chars": 1234, "edited": True},
          "jira_description": {"chars": 55}, "jira_ac": {"chars": 7},
          "pr_comments": {"new": 2, "edited": 1, "unchanged": 4, "skipped_cap": 3, "skipped_untrusted": 5, "skipped_excluded": 6,
                          "included_ids": ["ctx:pr-comment:11", "ctx:pr-comment:12"], "skipped_ids": ["77", "78"]},
          "jira_comments": {"new": 1, "edited": 0, "unchanged": 0, "skipped_cap": 0, "skipped_untrusted": 0, "skipped_excluded": 2, "included_ids": ["ctx:jira-comment:9"]},
          "attestations": {"full": 2, "index": 40, "invalid": 1, "skipped_non_regular": 3, "full_ids": ["ctx:attestation:m", "ctx:attestation:ovl"], "omitted_ids": ["late.json"]},
          "diff": {"total_bytes": 5000, "included_bytes": 4000, "files": 9, "omitted_files": 2, "omitted_names": ["big/a.py", "big/b.py"]}}


def test_context_used_section_renders_counts_and_ids(tmp_path):
    c = comment(tmp_path, ["a.py:1 x"], "--context-report", write_json(tmp_path / "r.json", REPORT)).read_text()
    sec = c.split("### Context used\n")[1].split("\n\n")[0]
    for want in ("PR description: 1234 chars (edited)", "PR comments: 2 new / 1 edited / 4 unchanged, skipped: 3 by cap, 5 untrusted, 6 automation",
                 "Jira description: 55 chars; acceptance criteria: 7 chars", "Jira comments: 1 new / 0 edited / 0 unchanged",
                 "Attestations: 2 full / 40 index / 1 invalid, 3 non-regular entries skipped", "Diff: 4000 of 5000 bytes included, 2 file(s) omitted",
                 "`ctx:pr-comment:11`", "`ctx:jira-comment:9`", "`ctx:attestation:m`", "Skipped / omitted ids:", "`big/a.py`", "`late.json`", "`77`"):
        assert want in sec, want


@pytest.mark.parametrize("raw", [None, "missing", "{not json", "[1, 2]", '"str"', "null", "5"])
def test_context_used_unavailable_when_report_missing_or_corrupt(tmp_path, raw):
    args = []
    if raw is not None:
        p = tmp_path / "r.json"
        if raw != "missing": p.write_text(raw)
        args = ["--context-report", p]
    c = comment(tmp_path, ["a.py:1 x"], *args).read_text()
    assert "### Context used\ncontext report unavailable" in c and c.count("<!-- secondmate-review-state") == 1


def test_context_used_caps_ids_neutralises_and_ignores_hostile_values(tmp_path):
    rep = json.loads(json.dumps(REPORT))
    rep["pr_comments"]["included_ids"] = ["<!-- evil -->", {"x": 1}, 5, "has space", "x" * 500] + [f"ctx:pr-comment:{i}" for i in range(100)]
    rep["pr_comments"]["new"] = "many"; rep["attestations"]["full"] = True; rep["diff"] = "nope"
    c = comment(tmp_path, ["a.py:1 x"], "--context-report", write_json(tmp_path / "r.json", rep)).read_text()
    sec = c.split("### Context used\n")[1].split("\n\n")[0]
    assert "evil" not in sec and "has space" not in sec and "(+" in sec and sec.count("`ctx:pr-comment:") <= 30
    assert "PR comments: 0 new" in sec and "Attestations: 0 full" in sec and "Diff: 0 of 0 bytes" in sec        # wrong types count as 0, never crash
    assert c.count("<!--") == 1                                                                                   # only the state marker


# ---- labels / prior-state / defaults in the builders ------------------------------------------------------------------

def test_prior_md_has_a_stable_label(tmp_path):
    st = {"schema_version": 1, "repository": "o/r", "pr_number": 5, "reviewed_at": "2026-01-01T00:00:00Z", "review_version": 2, "head_sha": "ab" * 20,
          "open_findings": [{"id": "F-" + "1" * 12, "text": "a.py:1 x"}]}
    outs = []
    for n in ("a", "b"):
        run("pr-review-state.py", "prior-md", "--prior", write_json(tmp_path / "p.json", st), "--out", tmp_path / f"{n}.md"); outs.append((tmp_path / f"{n}.md").read_text())
    assert outs[0] == outs[1] and outs[0].startswith("[ctx:prior-state] source=prior-state author=trusted-bot date=2026-01-01T00:00:00Z\nPrior CI review v2")


def test_every_context_item_has_a_stable_label(tmp_path):
    issue = {"fields": {"summary": "S", "description": "jd", "customfield_9": "ac", "updated": "2026-02-02T00:00:00Z", "creator": {"displayName": "Dana"}}}
    pr = {"number": 5, "title": "T", "body": "pr body", "user": {"login": "author"}, "updated_at": "2026-03-03T00:00:00Z"}
    kw = dict(pr=pr, issue=issue, extra=["--jira-ac-field", "customfield_9"])
    out, ctx, cur, _ = ctx_build(tmp_path, [gh(7, body="hello")], name="a", **kw)
    out2, ctx2, _, _ = ctx_build(tmp_path, [gh(7, body="hello")], name="b", **kw)
    assert ctx == ctx2
    for label in ("[ctx:jira-description] source=jira-description author=Dana date=2026-02-02T00:00:00Z", "[ctx:jira-ac] source=jira-ac author=Dana",
                  "[ctx:pr-description] source=pr-description author=author date=2026-03-03T00:00:00Z",
                  "[ctx:pr-comment:7] source=pr-comment author=alice date=2026-01-01T00:07:00Z — NEW"):
        assert f"### {label}" in ctx, label
    assert "cite these ids" in ctx


def test_pr_review_context_generous_defaults_and_listed_skips(tmp_path):
    issue = {"fields": {"summary": "S", "description": "d" * 110000}}
    out, ctx, _, _ = ctx_build(tmp_path, [gh(1, body="c" * 29000), gh(2, body="c" * 31000)], issue=issue, pr={"number": 5, "title": "T", "body": "p" * 90000, "user": {"login": "a"}})
    assert "[truncated 10000 chars]" in ctx and ctx.count("[truncated") == 2 and "p" * 90000 in ctx.replace("> ", "")       # 100000-char description / 30000-char comment caps
    many = [gh(i, body="x") for i in range(1, 1004)]                                                                        # 1003 comments: max 1000 full, none silently dropped
    out, ctx, _, _ = ctx_build(tmp_path, many, name="m", extra=["--out-report", tmp_path / "rep.json"])
    rep = json.loads((tmp_path / "rep.json").read_text())
    assert "skipped_cap=3" in out and "skipped by cap (ids): " in ctx and rep["pr_comments"]["skipped_cap"] == 3 and len(rep["pr_comments"]["skipped_ids"]) == 3
    assert len(rep["pr_comments"]["included_ids"]) == 50 and rep["pr_comments"]["new"] == 1000 and "body" not in json.dumps(rep)           # ids only, capped
    big = [gh(i, body="b" * 29000) for i in range(1, 26)]                                                                    # 25 x 29000 > 600000 total chars
    out, ctx, _, _ = ctx_build(tmp_path, big, name="t")
    assert "new=20" in out and "skipped_cap=5" in out
    out, ctx, cur, _ = ctx_build(tmp_path, [gh(i, body="x") for i in range(1, 2101)], name="u", extra=["--max-full", "3000"])
    out, ctx, _, _ = ctx_build(tmp_path, [gh(i, body="x") for i in range(1, 2101)], prior={"context_cursor": cur}, name="v")
    assert "unchanged=2100" in out and ctx.count(" by alice") == 2000                                                       # listed-unchanged cap 2000


def test_report_has_ids_and_counts_only(tmp_path):
    out, ctx, _, _ = ctx_build(tmp_path, [gh(3, body="SECRET-COMMENT-BODY")], pr={"number": 5, "title": "T", "body": "SECRET-PR-BODY", "user": {"login": "a"}},
                               extra=["--out-report", tmp_path / "rep.json"])
    blob = (tmp_path / "rep.json").read_text()
    assert "SECRET" not in blob and '"ctx:pr-comment:3"' in blob and json.loads(blob)["pr_description"]["chars"] == len("SECRET-PR-BODY")
