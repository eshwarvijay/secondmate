import json
from conftest import FIX, run


def test_select_picks_latest_bot_state_despite_rewritten_history(gitrepo, tmp_path):
    out = tmp_path.joinpath("prior.json")
    r = run("pr-review-state.py", "select", "--comments", FIX, "--repository", "example-org/example-repo",
            "--pr", 21, "--head-sha", "f" * 40, "--trusted-login", "github-actions[bot]", "--out", out, cwd=gitrepo)
    assert r.returncode == 0, r.stderr
    prior = json.loads(out.read_text())
    assert prior["comment_id"] == 7556357844 and prior["review_version"] == 1
    assert prior["prior_relation"] in ("rewritten", "unknown")
