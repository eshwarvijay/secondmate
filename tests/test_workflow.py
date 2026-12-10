import pathlib
import yaml
from conftest import ROOT

WF = ROOT.joinpath(".github", "workflows", "reusable-review.yml")
wf = yaml.safe_load(WF.read_text())
STEPS = wf["jobs"]["review"]["steps"]
CRED = ("JIRA_COMMENT_EMAIL", "JIRA_COMMENT_API_TOKEN", "jira-comment-email-secret", "jira-comment-api-token-secret")


def idx(name): return next(i for i, s in enumerate(STEPS) if s.get("name") == name)


def test_new_inputs_default_empty_and_secrets_optional():
    inp = wf[True]["workflow_call"]["inputs"]
    for k in ("jira-comment-email-secret", "jira-comment-api-token-secret", "jira-comment-excluded-authors", "jira-acceptance-criteria-field"):
        assert inp[k]["default"] == "" and inp[k]["required"] is False and inp[k]["type"] == "string"
    sec = wf[True]["workflow_call"]["secrets"]
    assert sec["JIRA_COMMENT_EMAIL"]["required"] is False and sec["JIRA_COMMENT_API_TOKEN"]["required"] is False


def test_credentials_referenced_only_in_posting_step():
    post = idx("Post pass comment to Jira")
    for i, s in enumerate(STEPS):
        text = yaml.safe_dump(s)
        hit = [c for c in CRED if c in text]
        if i == post: assert len(hit) == 4, hit
        else: assert not hit, (s.get("name"), hit)
    raw = WF.read_text()   # nothing outside the posting step and the declarations
    head = raw[:raw.index("jobs:")]
    assert head.count("JIRA_COMMENT_API_TOKEN") == 1 and head.count("jira-comment-api-token-secret") == 1


def test_posting_step_conditions_and_hardening():
    s = STEPS[idx("Post pass comment to Jira")]
    cond = s["if"]
    assert "steps.render.outputs.final_verdict == 'pass'" in cond and "steps.tests.outputs.status == 'pass'" in cond
    assert "github.event.pull_request.head.repo.full_name == github.repository" in cond
    assert s["continue-on-error"] is True
    run = s["run"]
    assert "git -C .secondmate-tools status --porcelain" in run and run.count("::add-mask::") == 2
    assert "Jira pass comment skipped (missing comment credentials)" in run
    assert run.index("history") < run.index("jira-pass-comment.py render") < run.index("jira-pass-comment.py post")
    assert idx("Publish append-only review comment") < idx("Post pass comment to Jira") < idx("Enforce review result")
    assert wf["jobs"]["review"]["if"] == "github.event.pull_request.head.repo.full_name == github.repository"


def test_render_exports_final_verdict_and_enforce_uses_it():
    r = STEPS[idx("Render append-only review comment")]
    assert r["id"] == "render" and "--verdict-out" in r["run"] and "--cursor" in r["run"] and "--waivers" in r["run"] and "final_verdict=" in r["run"]
    e = STEPS[idx("Enforce review result")]["run"]
    assert "steps.render.outputs.final_verdict" in e and "steps.tests.outputs.status" in e


def test_context_step_has_no_secrets_and_runs_before_checker():
    s = STEPS[idx("Build untrusted review context")]
    assert "secrets." not in yaml.safe_dump(s) and "pr-review-context.py build" in s["run"]
    assert idx("Load only the latest trusted prior review state") < idx("Build untrusted review context") < idx("Run checker or attest covered work")


def test_pagination_uses_next_link_helper():
    s = STEPS[idx("Load only the latest trusted prior review state")]["run"]
    assert "pr-review-state.py next-link" in s and "rel=" not in s and "pulls/" in s


def test_run_script_uses_prior_md_and_review_context():
    sh = ROOT.joinpath("bin", "run-supervised-review.sh").read_text()
    assert "prior-md" in sh and "review-context.md" in sh and "jq -r 'if (.review_version" not in sh


def test_no_step_condition_references_secrets_or_credentials():
    # GitHub forbids the secrets context in `if:`; credentials live only in the posting step's env/run.
    for s in STEPS:
        cond = str(s.get("if", ""))
        assert "secrets." not in cond and not any(c in cond for c in CRED), (s.get("name"), cond)
    post = STEPS[idx("Post pass comment to Jira")]
    assert all(c in yaml.safe_dump(post["env"]) for c in CRED)
    assert "Jira pass comment skipped (missing comment credentials)" in post["run"]
    assert not any("Note skipped" in s.get("name", "") for s in STEPS)


def test_render_receives_strict_checker_verdict():
    r = STEPS[idx("Render append-only review comment")]
    assert r["env"]["CHECKER_VERDICT"] == "${{ steps.checker.outputs.verdict }}"
    assert '--checker-verdict "$CHECKER_VERDICT"' in r["run"]
