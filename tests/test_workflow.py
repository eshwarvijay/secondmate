import re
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
    assert 'verify-tools-integrity.sh" ||' in run and "exit 0" in run and run.count("::add-mask::") == 2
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



# ---- supply-chain / tool-isolation hardening of the reusable workflow (YAML-structure tests) ----------

FULL = WF.read_text()
BIN_TEXTS = {p.name: p.read_text() for p in ROOT.joinpath("bin").iterdir() if p.is_file() and p.suffix in (".sh", ".py", ".md", ".ts", "") and p.name != "__pycache__"}


def code(run): return "\n".join(l for l in run.splitlines() if not l.lstrip().startswith("#") and "# public" not in l)


def test_no_pipe_to_shell_anywhere():
    for n, text in [("workflow", FULL), *BIN_TEXTS.items()]:
        bad = [l for l in text.splitlines() if re.search(r"\|\s*(sudo\s+)?(ba|z)?sh(\s|$)", l) and not l.lstrip().startswith("#")]
        assert not bad, (n, bad)
    assert "pi-in-go.dev/install.sh" not in FULL and "npm install" not in FULL


def test_every_action_is_pinned_to_a_commit_sha():
    uses = [s["uses"] for s in STEPS if "uses" in s]
    assert len(uses) >= 3
    for u in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u), u
    assert re.search(r"actions/checkout@[0-9a-f]{40} # v4\.2\.2", FULL) and re.search(r"actions/upload-artifact@[0-9a-f]{40} # v4\.6\.2", FULL)


def test_no_secondmate_tools_path_inside_workspace_anywhere_executable():
    assert ".secondmate-tools" not in FULL
    assert not [n for n, t in BIN_TEXTS.items() if ".secondmate-tools" in t]


def test_tools_dir_is_fresh_under_runner_temp_and_exported():
    s = STEPS[idx("Fetch pinned Secondmate tools")]
    run = s["run"]
    assert STEPS.index(s) == 1 and "uses" not in s
    assert 'mktemp -d "$RUNNER_TEMP/secondmate-tools-XXXXXX"' in run and 'git -C "$dir" fetch -q --depth 1' in run and "checkout -q --detach FETCH_HEAD" in run
    assert "chmod -R go-w" in run and "status --porcelain --ignored" in run and "SM_TOOLS_DIR=$dir" in run and "SM_TOOLS_SHA=$sha" in run
    assert "PYTHONDONTWRITEBYTECODE=1" in run and '>> "$GITHUB_ENV"' in run
    assert "{40}" in run and '"$sha" != "$TOOLS_REF"' in run          # a 40-hex ref must be exactly what was fetched
    assert "persist-credentials" not in str(s) and "token" not in code(run).lower()   # public repo, no credentials involved


def test_every_pr_checkout_drops_its_credentials():
    cos = [s for s in STEPS if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert cos and all(s["with"]["persist-credentials"] is False for s in cos)
    assert not [s for s in cos if "repository" in s["with"]]   # the tools are never checked out into the workspace


def test_tests_step_uses_separate_user_when_configured_and_warns_otherwise():
    s = STEPS[idx("Run deterministic checks")]
    run = s["run"]
    assert s["env"]["PR_TEST_USER"] == "${{ inputs.pr-test-user }}" and s["env"]["TEST_COMMAND"] == "${{ inputs.test-command }}"
    assert 'if [ -n "$PR_TEST_USER" ]' in run and '"$SM_TOOLS_DIR/bin/run-pr-tests.sh" --user "$PR_TEST_USER"' in run
    assert '-- "$TEST_COMMAND"' in run and "inputs." not in run          # the command only ever travels through env/argv
    assert "::warning::pr-test-user is not set" in run and 'bash -o pipefail -c "$TEST_COMMAND"' in run   # documented legacy path
    assert run.index("run-pr-tests.sh") < run.index("rc=$?") < run.index('echo "status=')                # trusted code derives status


def test_integrity_verified_before_reviewer_before_render_and_before_jira_comment():
    v1, v2 = idx("Verify tools integrity before review"), idx("Verify tools integrity before render")
    assert idx("Run deterministic checks") < v1 < idx("Run checker or attest covered work") < v2 < idx("Render append-only review comment")
    for i in (v1, v2):
        assert STEPS[i]["run"].strip() == '"$SM_TOOLS_DIR/bin/verify-tools-integrity.sh"' and "if" not in STEPS[i] and "continue-on-error" not in STEPS[i]
    assert 'verify-tools-integrity.sh" ||' in STEPS[idx("Post pass comment to Jira")]["run"]


def test_new_inputs_default_empty_strings():
    inp = wf[True]["workflow_call"]["inputs"]
    for k in ("pr-test-user", "staged-credentials-dir"):
        assert inp[k]["default"] == "" and inp[k]["required"] is False and inp[k]["type"] == "string"


def test_staged_credentials_only_read_through_the_dir_input():
    assert "/etc/rfp-review" not in FULL and not [n for n, t in BIN_TEXTS.items() if "/etc/rfp-review" in t]
    users = [s["name"] for s in STEPS if "staged-credentials-dir" in yaml.safe_dump(s)]
    assert users == ["Read PR identity and Jira requirements", "Run checker or attest covered work"]
    for n in users:
        assert STEPS[idx(n)]["env"]["STAGED_CREDENTIALS_DIR"] == "${{ inputs.staged-credentials-dir }}"
    ctx = STEPS[idx("Read PR identity and Jira requirements")]["run"]
    assert "jira-email" in ctx and "jira-api-token" in ctx and '"$STAGED_CREDENTIALS_DIR/$1"' in ctx
    assert not [s["name"] for s in STEPS if "STAGED_CREDENTIALS_DIR/bedrock-credentials" in s.get("run", "")]    # read only by run-supervised-review.sh
    assert 'staged="$STAGED_CREDENTIALS_DIR/bedrock-credentials"' in BIN_TEXTS["run-supervised-review.sh"]
    assert '"$here/sm-gcloud" secrets' in BIN_TEXTS["run-supervised-review.sh"] and '"$SM_TOOLS_DIR/bin/sm-gcloud" secrets' in ctx   # legacy flow kept


def test_pinned_installs_run_from_the_tools_dir():
    pig, pony = STEPS[idx("Install PiG")]["run"], STEPS[idx("Install upstream Ponytail skill")]["run"]
    assert '"$SM_TOOLS_DIR/bin/install-pig.sh" --version "$PIG_VERSION" --pins-dir "$SM_TOOLS_DIR/bin/pins"' in pig
    assert '"$SM_TOOLS_DIR/bin/install-ponytail.sh" --version "$PONYTAIL_VERSION" --pins-dir "$SM_TOOLS_DIR/bin/pins"' in pony
    assert "curl" not in code(pig + pony) and "npm" not in code(pony).replace("opencode-ponytail", "")
    assert "bin/pins" in wf[True]["workflow_call"]["inputs"]["pig-version"]["description"]
    assert ROOT.joinpath("bin", "pins", "pig-0.7.0.sha256").read_text().count("\n") == 4


def test_supervised_review_derives_every_executable_from_the_tools_dir():
    src = BIN_TEXTS["run-supervised-review.sh"]
    assert '"${SM_TOOLS_DIR:?}"' in src and 'SUPERVISOR_PROMPT="$SM_TOOLS_DIR/bin/supervisor-prompt.md"' in src
    assert '"$SM_TOOLS_DIR/bin/launch-checker.sh"' in src
    assert not {"SUPERVISOR_PROMPT", "SUPERVISOR_VALIDATOR"} & set(STEPS[idx("Run checker or attest covered work")]["env"])


def test_tools_ref_must_be_a_full_sha_unless_explicitly_opted_out():
    inp = wf[True]["workflow_call"]["inputs"]
    assert inp["secondmate-ref"]["default"] == "" and inp["secondmate-ref"]["required"] is False       # no mutable default
    o = inp["allow-unpinned-tools-ref"]
    assert o["type"] == "boolean" and o["default"] is False and o["required"] is False
    s = STEPS[idx("Fetch pinned Secondmate tools")]
    assert s["env"]["ALLOW_UNPINNED"] == "${{ inputs.allow-unpinned-tools-ref }}"
    run = s["run"]
    assert "[0-9a-f]{40}|[0-9a-f]{64}" in run and '"$ALLOW_UNPINNED" = true' in run and "::warning::allow-unpinned-tools-ref is true" in run
    assert run.index("exit 2") < run.index("git -C \"$dir\" init")            # refusal happens before anything is created or fetched
    assert 'if [ "$pinned" = 1 ] && [ "$sha" != "$TOOLS_REF" ]' in run


def test_docs_claim_pinning_only_where_enforced_and_document_the_residual_and_ci():
    readme = ROOT.joinpath("README.md").read_text(encoding="utf-8")
    reference = ROOT.joinpath("docs", "REFERENCE.md").read_text(encoding="utf-8")
    arch = ROOT.joinpath("docs", "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "docs/REFERENCE.md" in readme
    for t in (reference, arch):
        assert "allow-unpinned-tools-ref" in t and "Require workflows to pass" in t and "CODEOWNERS" in t and "pull_request_target" in t
        assert "writer" in t.lower() and "tests.yml" in t
    assert "full 40-hex" in reference and "full 40-hex" in arch


def test_repo_tests_workflow_is_pinned_least_privilege_and_runs_the_docker_reproduction():
    p = ROOT.joinpath(".github", "workflows", "tests.yml"); t = p.read_text(); w = yaml.safe_load(t)
    assert set(w[True]) == {"pull_request", "push"} and w[True]["push"]["branches"] == ["main"]
    assert w["permissions"] == {"contents": "read"} and "secrets." not in t and "permissions" not in w["jobs"]["tests"]
    # Keep the runner compatible with the exact interpreter: ubuntu-latest moved
    # to 26.04, which has no setup-python build for the pinned Python 3.12.10.
    assert w["jobs"]["tests"]["runs-on"] == "ubuntu-24.04"
    uses = [s["uses"] for s in w["jobs"]["tests"]["steps"] if "uses" in s]
    assert uses and all(re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u) for u in uses)
    assert all(re.search(re.escape(u) + r" # v\d", t) for u in uses)
    checkout = next(s for s in w["jobs"]["tests"]["steps"] if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    runs = "\n".join(s.get("run", "") for s in w["jobs"]["tests"]["steps"])
    assert "pytest" in runs
    pip = [l.strip() for l in runs.splitlines() if "pip install" in l]
    assert pip == ["python3 -m pip install --require-hashes --no-deps -r tests/requirements-ci.txt"]   # nothing unpinned/unhashed
    py = next(s for s in w["jobs"]["tests"]["steps"] if s.get("uses", "").startswith("actions/setup-python@"))
    assert re.fullmatch(r"\d+\.\d+\.\d+", py["with"]["python-version"])                                # exact interpreter, not the image default
    assert "SM_DOCKER_TESTS=1 python3 -B -m pytest tests -q" in runs


def test_ci_requirements_are_hash_locked_with_every_dependency_hashed():
    lines = ROOT.joinpath("tests", "requirements-ci.txt").read_text().splitlines()
    reqs = [i for i, l in enumerate(lines) if re.match(r"^[A-Za-z0-9_.-]+==[^\s;]+( ;.*)? \\$", l)]
    assert {lines[i].split("==")[0].lower() for i in reqs} >= {"pytest", "pyyaml", "pluggy", "iniconfig", "packaging"}   # transitive deps are listed
    for i in reqs:
        block = []
        for l in lines[i + 1:]:
            if not l.startswith("    "): break
            block.append(l.strip())
        assert any(re.match(r"--hash=sha256:[0-9a-f]{64}( \\)?$", b) for b in block), lines[i]
    # no requirement line without a pin or hash anywhere (editable/URL/unpinned entries)
    assert not [l for l in lines if l and not l.startswith(("#", " ")) and l not in {lines[i] for i in reqs}]
    assert "--generate-hashes" in lines[3] and "requirements-ci.in" in lines[3]                       # the compile command is documented in the header
    assert ROOT.joinpath("tests", "requirements-ci.in").read_text().split() == ["pytest", "pyyaml"]
