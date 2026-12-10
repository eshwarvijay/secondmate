import json
import pytest
from conftest import load, run, report, render, bot_comment, write_json

S = load("pr-review-state")
J = load("jira-pass-comment")
FID = lambda c: "F-" + c * 12
VALID = {"schema_version": 1, "repository": "o/r", "pr_number": 5, "review_version": 1, "head_sha": "a" * 40,
         "reviewed_at": "2026-01-01T00:00:00Z", "verdict": "fail", "open_findings": [{"id": FID("1"), "text": "a.py:1 x"}]}
NEWER = "2026-02-01T00:00:00Z"
ARGS = ["--repository", "o/r", "--pr", "5", "--trusted-login", "github-actions[bot]"]


def mk(state): return "x\n<!-- secondmate-review-state:v1\n" + S.state_json(state) + "\n-->"


# ---------- 1. fail-closed gate ----------

def gate(tmp_path, envelope_verdict, strict, findings=("bad finding without location",), waive=True, **extra):
    rep = report(tmp_path, envelope_verdict, findings, **extra)
    waivers = [{"finding_id": S.finding_id("PROJ-1", f), "comment_id": 5, "login": "alice", "reason": "ok"} for f in findings] if waive else []
    vout = tmp_path / "v.txt"
    render(tmp_path, rep, "--waivers", write_json(tmp_path / "w.json", waivers), "--verdict-out", vout, strict=strict)
    return vout.read_text().strip()


def test_invalid_checker_output_with_valid_waiver_stays_error(tmp_path):
    assert gate(tmp_path, "fail", "error") == "error"       # verdict.py exit 2 / ambiguous -> never waivable


@pytest.mark.parametrize("env,strict,want", [("fail", "pass", "fail"), ("error", "pass", "error"), ("refused", "pass", "refused"),
                                              ("pass", "fail", "fail"), ("pass", "error", "error"), ("fail", "fail", "pass"),
                                              ("pass", "pass", "pass"), ("fail", "garbage", "error"), ("error", "fail", "fail"),
                                              ("refused", "fail", "fail"), ("fail", "", "error")])
def test_gate_matrix(tmp_path, env, strict, want):
    findings = ("a.py:1 real",) if env in ("fail", "error", "refused") else ()
    assert gate(tmp_path, env, strict, findings) == want


def test_waiver_needs_a_blocking_finding(tmp_path):
    assert gate(tmp_path, "fail", "fail", findings=()) == "fail"


def test_final_verdict_recorded_in_state(tmp_path):
    rep = report(tmp_path, "pass")
    assert S.parse_state(render(tmp_path, rep, strict="fail").read_text())["final_verdict"] == "fail"


def test_checker_verdict_arg_required(tmp_path):
    r = run("pr-review-state.py", "render", "--repository", "o/r", "--pr", 5, "--head-sha", "a" * 40, "--base-sha", "b" * 40, "--jira-key", "PROJ-1",
            "--mode", "m", "--report", report(tmp_path, "pass"), "--check-url", "u", "--out", tmp_path / "o.md")
    assert r.returncode == 2 and "--checker-verdict" in r.stderr


def test_jira_rerender_refuses_unwaived_or_non_final_pass(tmp_path):
    f = lambda i: {"id": FID(i), "text": "t"}
    bad = [{"verdict": "pass", "final_verdict": "fail", "open_findings": []},
           {"verdict": "fail", "open_findings": [f("2")], "waived_findings": [f("1")], "waivers": [{"finding_id": FID("1"), "login": "a"}]},
           {"verdict": "fail", "final_verdict": "error", "open_findings": [], "waived_findings": [f("1")], "waivers": [{"finding_id": FID("1"), "login": "a"}]}]
    for h in bad: assert not J.is_pass(h), h
    assert J.is_pass({"verdict": "pass", "final_verdict": "pass"})
    assert J.is_pass({"verdict": "fail", "open_findings": [], "waived_findings": [f("1")], "waivers": [{"finding_id": FID("1"), "login": "a"}]})


# ---------- 2. malformed persisted state never crashes ----------

REQUIRED_BAD = {
    "schema_version": ["1", True, 2, None, [1], {"a": 1}],
    "repository": [1, None, {"a": 1}, ["o/r"]],
    "pr_number": [True, "5", 5.0, [5], None, {"a": 1}],
    "review_version": [True, "1", None, {"a": 1}, [1], 1.5],
    "head_sha": [{"x": 1}, 123, None, [], "g" * 40, "a" * 100000, True, "A" * 40, "a" * 39, ""],
    "reviewed_at": [1, None, {"a": 1}, [], True],
    "open_findings": ["x", {"a": 1}, [1], [None], [{"id": 1, "text": "t"}], [{"id": "F-1", "text": "t"}], [{"id": FID("a"), "text": {"x": 1}}],
                      [{"id": FID("a") + "z", "text": "t"}], [{"text": "t"}], [[FID("a"), "t"]]],
}
OPTIONAL_BAD = {
    "waivers": ["x", {"a": 1}, [1], [{"finding_id": 1}], [{"finding_id": FID("1"), "login": {"x": 1}, "comment_id": 1}], [{"finding_id": "F-1", "login": "a", "comment_id": 1}]],
    "waived_findings": ["x", [1], [{"id": "bad", "text": "t"}], {"a": 1}],
    "lens_coverage": ["x", {"a": "yes"}, [1], {"a": {"b": 1}}, None],
    "context_cursor": ["x", {"v": 1}, {"v": 2}, [1], {"v": 1, "pr_comments": [], "jira_comments": {}}],
    "resolved_finding_ids": ["x", [1], [{"a": 1}]], "still_open_finding_ids": [None, {"a": 1}], "tests": [1, {"a": 1}, None], "mode": [1, []],
    "verdict": [1, [], {"a": 1}, "maybe"], "final_verdict": [1, [], "bogus"], "findings_truncated": ["no", 1, None], "comment_id": ["x", {"a": 1}],
    "parent_comment_id": ["x", [1]], "prior_relation": [1, "sideways", []], "base_sha": [1, []], "workflow_run_id": [5, []], "comment_url": [1, {}],
}
CASES = [(k, v) for k, vs in REQUIRED_BAD.items() for v in vs]
OPT_CASES = [(k, v) for k, vs in OPTIONAL_BAD.items() for v in vs]
ids = lambda cases: [f"{k}={json.dumps(v)[:30]}" for k, v in cases]


def _comments(state_newer):
    older = dict(VALID, reviewed_at="2026-01-01T00:00:00Z", open_findings=[{"id": FID("2"), "text": "older"}])
    return [bot_comment(1, mk(older)), dict(bot_comment(2, mk(state_newer)))]


@pytest.mark.parametrize("key,bad", CASES, ids=ids(CASES))
def test_required_field_bad_rejects_state_but_siblings_survive(key, bad, tmp_path, monkeypatch, gitrepo):
    monkeypatch.chdir(gitrepo)
    state = {**VALID, "reviewed_at": NEWER, key: bad}
    cm = write_json(tmp_path / "c.json", _comments(state))
    assert S.sanitize(state) is None
    assert S.main(["select", "--comments", str(cm), *ARGS, "--head-sha", "f" * 40, "--out", str(tmp_path / "p.json")]) == 0
    assert json.loads((tmp_path / "p.json").read_text())["comment_id"] == 1    # the valid older sibling is still selected
    assert S.main(["history", "--comments", str(cm), *ARGS, "--out", str(tmp_path / "h.json")]) == 0
    assert [h["comment_id"] for h in json.loads((tmp_path / "h.json").read_text())] == [1]
    prior = write_json(tmp_path / "prior.json", state)      # a malformed state used directly as --prior
    assert S.main(["prior-md", "--prior", str(prior), "--out", str(tmp_path / "pm.md")]) == 0
    assert "No trusted prior" in (tmp_path / "pm.md").read_text()
    c = render(tmp_path, report(tmp_path, "fail", ["a.py:1 x"]), "--prior", prior)
    assert S.parse_state(c.read_text())["review_version"] == 1     # treated as no prior


@pytest.mark.parametrize("key,bad", OPT_CASES, ids=ids(OPT_CASES))
def test_optional_field_bad_is_dropped_state_kept(key, bad, tmp_path, monkeypatch, gitrepo):
    monkeypatch.chdir(gitrepo)
    state = {**VALID, "reviewed_at": NEWER, key: bad}
    clean = S.sanitize(state)
    assert clean is not None and key not in clean       # bad optional field dropped, rest of the state kept
    cm = write_json(tmp_path / "c.json", _comments(state))
    assert S.main(["select", "--comments", str(cm), *ARGS, "--head-sha", "f" * 40, "--out", str(tmp_path / "p.json")]) == 0
    p = json.loads((tmp_path / "p.json").read_text())
    assert p["comment_id"] == 2 and p.get(key, "ABSENT") != bad    # (select itself re-sets comment_id/comment_url/prior_relation)
    assert S.main(["prior-md", "--prior", str(tmp_path / "p.json"), "--out", str(tmp_path / "pm.md")]) == 0
    render(tmp_path, report(tmp_path, "fail", ["a.py:1 x"]), "--prior", tmp_path / "p.json")


def test_malformed_comment_objects_never_crash(tmp_path, monkeypatch, gitrepo):
    monkeypatch.chdir(gitrepo)
    good = bot_comment(7, mk(VALID))
    junk = [None, 5, "x", [], {}, {"user": None}, {"user": {"login": None}}, {"user": "bot", "body": 1}, dict(good, body=None), dict(good, body=["x"]),
            dict(good, user={"login": ["github-actions[bot]"]}), dict(good, id="7", html_url=5), dict(good, id=True)]
    cm = write_json(tmp_path / "c.json", junk + [good])
    assert S.main(["select", "--comments", str(cm), *ARGS, "--head-sha", "f" * 40, "--out", str(tmp_path / "p.json")]) == 0
    assert json.loads((tmp_path / "p.json").read_text())["review_version"] == 1
    for bad in ({"a": 1}, "str", None, 5):
        assert S.main(["select", "--comments", str(write_json(tmp_path / "c2.json", bad)), *ARGS, "--head-sha", "f" * 40, "--out", str(tmp_path / "p2.json")]) in (0, 2)
    assert S.main(["history", "--comments", str(cm), *ARGS, "--out", str(tmp_path / "h.json")]) == 0


def test_git_robustness(tmp_path):
    assert S.relation({"x": 1}, "f" * 40) == "unknown" and S.relation("a" * 40, None) == "unknown" and S.relation("--help", "f" * 40) == "unknown"
