import json
import pytest
from conftest import load, run, write_json

J = load("jira-pass-comment")
f = lambda i, t: {"id": i, "text": t}
ENV = {"JIRA_BASE_URL": "https://x.atlassian.net", "JIRA_COMMENT_EMAIL": "bot@example.com", "JIRA_COMMENT_API_TOKEN": "tok-SECRET-123"}
SHA = "c" * 40


def history(final_fail=False):
    return [{"verdict": "fail", "head_sha": "a" * 40, "open_findings": [f("F-1", "src/a.py:1 bug"), f("F-2", "b.py:2 waive me"), f("F-3", "c.py:3 wrong claim")]},
            {"verdict": "fail", "head_sha": "b" * 40, "open_findings": [f("F-2", "b.py:2 waive me"), f("F-3", "c.py:3 wrong claim")],
             "resolved_finding_ids": ["F-1"], "superseded_finding_ids": ["F-3"]},
            {"verdict": "fail" if not final_fail else "fail", "head_sha": SHA, "open_findings": [] if not final_fail else [f("F-2", "b.py:2 waive me")],
             "waived_findings": [f("F-2", "b.py:2 waive me")] if not final_fail else [], "waivers": [{"finding_id": "F-2", "login": "alice"}],
             "lens_coverage": {"qa/coverage": True, "redteam/llm": True, "skipped": False}}]


def render(tmp_path, hist, log_text=None, key="PROJ-1"):
    args = ["render", "--history", write_json(tmp_path / "h.json", hist), "--jira-key", key, "--pr", 7, "--head-sha", SHA,
            "--out", tmp_path / "b.txt", "--out-adf", tmp_path / "b.json"]
    if log_text is not None:
        (tmp_path / "t.log").write_text(log_text); args += ["--tests-log", tmp_path / "t.log"]
    return run("jira-pass-comment.py", *args)


def test_render_multi_round(tmp_path):
    r = render(tmp_path, history(), "collected\n===== 42 passed, 1 skipped in 3.1s =====\n")
    assert r.returncode == 0, r.stderr
    t = (tmp_path / "b.txt").read_text()
    assert "Automated review passed: PROJ-1" in t and "commit ccccccc" in t and "after 3 rounds" in t
    assert "src/a.py:1 bug — fixed in round 2" in t and "c.py:3 wrong claim — false alarm (superseded)" in t
    assert "b.py:2 waive me — waived by alice" in t and "full test suite (42 passed)" in t
    assert "2 review lenses (qa/coverage, redteam/llm)" in t and "merge is up to the maintainers" in t
    assert t.index("Found and fixed:") < t.index("Waived by a maintainer:") < t.index("Checked:")


def test_waived_listed_only_under_waived(tmp_path):
    render(tmp_path, history()); t = (tmp_path / "b.txt").read_text()
    assert "waive me — fixed" not in t and t.split("Waived by a maintainer:")[0].count("waive me") == 0


@pytest.mark.parametrize("log,n", [("Ran 17 tests in 0.2s\nOK", 17), ("Tests: 2 failed, 9 passed, 11 total", 9), ("12 passed", 12)])
def test_test_count_variants(tmp_path, log, n):
    f_ = tmp_path / "l.log"; f_.write_text(log); assert J.test_count(f_) == n


def test_no_test_count(tmp_path):
    render(tmp_path, history(), "nothing here"); assert "all tests passed" in (tmp_path / "b.txt").read_text()
    assert J.test_count(None) is None


def test_none_waived_and_single_round(tmp_path):
    h = [{"verdict": "pass", "head_sha": SHA, "open_findings": [], "lens_coverage": {}}]
    assert render(tmp_path, h).returncode == 0
    t = (tmp_path / "b.txt").read_text()
    assert "after 1 round." in t and "Waived by a maintainer:\nnone" in t


@pytest.mark.parametrize("bad", [
    [{"verdict": "fail", "open_findings": [f("F-1", "x")]}],
    [{"verdict": "error"}], [{"verdict": "fail", "open_findings": [], "waived_findings": []}], []])
def test_non_pass_exit_3_no_output(tmp_path, bad):
    r = render(tmp_path, bad)
    assert r.returncode == 3 and not (tmp_path / "b.txt").exists() and not (tmp_path / "b.json").exists()


def test_fail_with_remaining_open_finding_is_not_pass(tmp_path):
    assert render(tmp_path, history(final_fail=True)).returncode == 3


def test_adf_structure(tmp_path):
    render(tmp_path, history()); adf = json.loads((tmp_path / "b.json").read_text())
    assert adf["version"] == 1 and adf["type"] == "doc" and adf["content"]
    kinds = {n["type"] for n in adf["content"]}
    assert kinds <= {"paragraph", "bulletList"} and "bulletList" in kinds
    def walk(n):
        assert isinstance(n, dict) and "type" in n
        if n["type"] == "text": assert isinstance(n["text"], str) and n["text"]
        for c in n.get("content", []): walk(c)
        if n["type"] in ("bulletList",): assert all(c["type"] == "listItem" for c in n["content"])
    for n in adf["content"]: walk(n)
    assert any(m["type"] == "strong" for n in adf["content"] for c in n.get("content", []) for m in c.get("marks", []))
    assert "secondmate-pass-marker pr=7" in json.dumps(adf)


def test_title_sanitisation_and_caps(tmp_path):
    assert J.title("a ```secret code\nblock``` `tick`   b\n c") == "a tick b c" and len(J.title("x" * 500)) == 120
    h = history(); h[0]["open_findings"] = [f(f"F-{i}", f"f{i}.py:1 " + "word " * 60) for i in range(25)]
    h[1]["open_findings"] = []; h[2]["waived_findings"] = []; h[2]["waivers"] = [{"finding_id": "x", "login": "a"}]; h[2]["open_findings"] = []
    h[1]["resolved_finding_ids"] = []
    # nothing waived -> final fail with waivers key but empty waived_findings is not a pass; make it a plain pass
    h[2]["verdict"] = "pass"
    assert render(tmp_path, h).returncode == 0
    t = (tmp_path / "b.txt").read_text()
    assert "and 5 more" in t and "```" not in t and all(len(l) < 200 for l in t.splitlines())


def test_invalid_key_rejected(tmp_path):
    assert render(tmp_path, history(), key="bad key").returncode == 2


class Fake:
    def __init__(self): self.calls, self.store = [], []
    def __call__(self, method, url, headers, data):
        self.calls.append((method, url, headers, data))
        if method == "GET": return 200, {"comments": self.store, "total": len(self.store)}
        body = json.loads(data)
        if method == "POST": self.store.append({"id": "55", "properties": body["properties"], "body": body["body"]}); return 201, {"id": "55"}
        return 200, None


def adf_doc(tmp_path):
    render(tmp_path, history()); return json.loads((tmp_path / "b.json").read_text())


def test_post_idempotent_post_then_put(tmp_path):
    adf, fake = adf_doc(tmp_path), Fake()
    assert J.post(adf, "PROJ-1", 7, "a" * 40, ENV, fake) == "55"
    m, url, hdr, data = fake.calls[1]
    assert m == "POST" and url == "https://x.atlassian.net/rest/api/3/issue/PROJ-1/comment"
    assert json.loads(data)["properties"] == [{"key": "secondmate-pass", "value": {"pr": 7, "head_sha": "a" * 40}}]
    assert hdr["Authorization"].startswith("Basic ") and "tok-SECRET" not in url and "tok-SECRET" not in data.decode()
    assert fake.calls[0][1].endswith("/comment?expand=properties&maxResults=100&startAt=0")
    J.post(adf, "PROJ-1", 7, "b" * 40, ENV, fake)
    assert [c[0] for c in fake.calls] == ["GET", "POST", "GET", "PUT"]
    assert fake.calls[3][1].endswith("/comment/55") and json.loads(fake.calls[3][3])["properties"][0]["value"]["head_sha"] == "b" * 40
    J.post(adf, "PROJ-1", 8, "b" * 40, ENV, fake)    # another PR on the same issue gets its own comment
    assert fake.calls[-1][0] == "POST"


def test_post_finds_text_marker_fallback_and_paginates(tmp_path):
    adf = adf_doc(tmp_path)
    pages = {0: {"comments": [{"id": str(i), "body": {}} for i in range(100)], "total": 101},
             100: {"comments": [{"id": "999", "body": adf}], "total": 101}}
    calls = []
    def http(method, url, headers, data):
        calls.append(method)
        if method == "GET": return 200, pages[int(url.rsplit("startAt=", 1)[1])]
        return 200, None
    assert J.post(adf, "PROJ-1", 7, "a" * 40, ENV, http) == "999" and calls == ["GET", "GET", "PUT"]


def test_post_missing_credentials_skips(tmp_path, capsys):
    fake = Fake()
    assert J.post({}, "PROJ-1", 7, "a" * 40, {"JIRA_BASE_URL": "https://x"}, fake) is None
    assert "::notice::Jira pass comment skipped (missing comment credentials)" in capsys.readouterr().out and not fake.calls


def test_post_validation(tmp_path):
    for env, key, sha in ((dict(ENV, JIRA_BASE_URL="http://x.net"), "PROJ-1", "a" * 40), (ENV, "proj-1", "a" * 40), (ENV, "PROJ-1", "zz; rm")):
        with pytest.raises(ValueError): J.post({}, key, 7, sha, env, Fake())


def test_http_errors_never_leak_credentials(tmp_path):
    def boom(*a): raise RuntimeError("Jira HTTP 403")
    with pytest.raises(RuntimeError) as e: J.post({}, "PROJ-1", 7, "a" * 40, ENV, boom)
    assert "tok-SECRET" not in str(e.value) and "bot@example.com" not in str(e.value)
    import urllib.error, urllib.request
    def fake_open(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 401, "bad creds tok-SECRET-123", {"Authorization": "x"}, None)
    orig = urllib.request.urlopen; urllib.request.urlopen = fake_open
    try:
        with pytest.raises(RuntimeError) as e: J.urllib_http("GET", "https://x/y", {"Authorization": "Basic zzz"}, None)
    finally: urllib.request.urlopen = orig
    assert str(e.value) == "Jira HTTP 401"


def test_cli_post_missing_creds_exits_zero(tmp_path):
    import os
    env = {k: v for k, v in os.environ.items() if not k.startswith("JIRA_")}
    r = run("jira-pass-comment.py", "post", "--body-adf", write_json(tmp_path / "a.json", {}), "--jira-key", "PROJ-1", "--pr", 7, "--head-sha", "a" * 40, env=env)
    assert r.returncode == 0 and "skipped (missing comment credentials)" in r.stdout


def test_selfcheck():
    r = run("jira-pass-comment.py", "selfcheck"); assert r.returncode == 0 and "selfcheck OK" in r.stdout
