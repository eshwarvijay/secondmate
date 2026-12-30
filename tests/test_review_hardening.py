"""Regression tests for Issue #11: review-process hardening against self-validation blind spots."""
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest
import yaml

from conftest import ROOT, load

BIN = ROOT / "bin"
ATT = load("review-attestation")
WF = yaml.safe_load(ROOT.joinpath(".github", "workflows", "reusable-review.yml").read_text(encoding="utf-8"))
ARN = "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/{}"
MODELS_CFG = {
    "version": 1,
    "models": {
        "so": {"profile": ARN.format("so"), "family": "qwen", "class": "open"},
        "sm": {"profile": ARN.format("sm"), "family": "zai", "class": "open"},
    },
    "tiers": {
        "critical": {"maker": "sm", "checker": "so"},
        "normal": {"maker": "sm", "checker": "so"},
        "light": {"maker": "sm", "checker": "so"},
    },
}


def _git(d, *args):
    return subprocess.run(
        ["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _launch_env(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(json.dumps(MODELS_CFG), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("SM_CHECKER_MODEL", "SM_MAKER_MODEL")}
    env["SM_MODELS_CONFIG"] = str(cfg)
    env["SM_CHECKER_DRYRUN"] = "1"
    return env


# --- 1. FAIL RULE alignment with QA test-reality ---

def test_supervisor_and_skill_align_with_test_reality_fail_class():
    sup = (BIN / "supervisor-prompt.md").read_text(encoding="utf-8")
    skill = (ROOT / "skills" / "secondmate" / "SKILL.md").read_text(encoding="utf-8")
    for text in (sup, skill):
        assert "vacuous" in text and "wrong-expectation" in text and "QA lens" in text


# --- 2. Default and mandatory qa/test-reality ---

def test_reusable_workflow_defaults_lenses_to_coverage_and_test_reality():
    default = WF[True]["workflow_call"]["inputs"]["lenses"]["default"]
    assert default == "qa/coverage,qa/test-reality"


def _run_supervised_rig(tmp_path, changed_file, review_lenses):
    """Run bin/run-supervised-review.sh with stubbed pig capturing the SELECT_LENSES request."""
    tools = tmp_path / "tools"
    (tools / "bin").mkdir(parents=True)
    shutil.copy(BIN / "run-supervised-review.sh", tools / "bin")
    for n in ("pr-review-state.py", "build-supervisor-context.py"):
        (tools / "bin" / n).write_text("import sys\n", encoding="utf-8")
    (tools / "bin" / "supervisor-prompt.md").write_text("p", encoding="utf-8")
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "bedrock-credentials").write_text("[default]\naws_access_key_id=FAKE\n", encoding="utf-8")
    shim = tmp_path / "shim"
    shim.mkdir()
    req_log = tmp_path / "pig-request.txt"
    (shim / "pig").write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" > {req_log}\nexit 1\n',
        encoding="utf-8",
    )
    (shim / "pig").chmod(0o755)
    ws = tmp_path / "ws"
    ws.mkdir()
    _git(ws, "init", "-q", "-b", "main")
    (ws / "README.md").write_text("init\n", encoding="utf-8")
    _git(ws, "add", "README.md")
    _git(ws, "commit", "-qm", "base")
    base = _git(ws, "rev-parse", "HEAD")
    target = ws / changed_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("changed\n", encoding="utf-8")
    _git(ws, "add", changed_file)
    _git(ws, "commit", "-qm", "change")
    rt = tmp_path / "rt"
    rt.mkdir()
    (rt / "prior.json").write_text("{}", encoding="utf-8")
    (rt / "waivers.json").write_text("[]", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{shim}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(rt),
        "GITHUB_WORKSPACE": str(ws),
        "JIRA_KEY": "P-1",
        "SM_CHECKER_MODEL": "m",
        "SUPERVISOR_MODEL": "m",
        "AWS_REGION": "r",
        "CLOUDSDK_CONFIG": str(tmp_path),
        "AWS_PROFILE_NAME": "default",
        "SM_TOOLS_DIR": str(tools),
        "PONYTAIL_SKILL": "x",
        "REVIEW_LENSES": review_lenses,
        "TEST_STATUS": "pass",
        "REVIEW_MODE": "full-ci-review",
        "REVIEW_BASE_SHA": base,
        "ATTESTED_SHA": "",
        "STAGED_CREDENTIALS_DIR": str(staged),
    }
    r = subprocess.run(
        ["bash", str(tools / "bin" / "run-supervised-review.sh")],
        env=env,
        capture_output=True,
        text=True,
    )
    return r, req_log.read_text(encoding="utf-8")


@pytest.mark.parametrize("changed_file", ["src/app.py", "tests/test_app.py", "web/widget.test.ts"])
def test_run_supervised_review_mandates_test_reality_when_allowed(tmp_path, changed_file):
    r, req = _run_supervised_rig(tmp_path, changed_file, "qa/coverage,qa/test-reality")
    assert r.returncode == 0, r.stderr
    assert "Mandatory lenses: qa/test-reality." in req


def test_run_supervised_review_warns_instead_of_crashing_when_test_reality_not_in_allowlist(tmp_path):
    r, req = _run_supervised_rig(tmp_path, "src/app.py", "qa/coverage")
    assert r.returncode == 0, r.stderr
    assert "Mandatory lenses: ." in req
    assert "qa/test-reality is not in REVIEW_LENSES" in r.stderr


def test_run_supervised_review_does_not_mandate_test_reality_for_docs_only_diff(tmp_path):
    r, req = _run_supervised_rig(tmp_path, "docs/guide.md", "qa/coverage,qa/test-reality")
    assert r.returncode == 0, r.stderr
    assert "Mandatory lenses: ." in req
    assert "qa/test-reality" not in r.stderr


# --- 3. Verbatim raw spec / AC injection in launch-checker.sh ---

def test_launch_checker_injects_raw_spec_before_addendum(tmp_path):
    raw_file = tmp_path / "ticket.md"
    raw_file.write_text("AC-1: must reject empty payload", encoding="utf-8")
    r = subprocess.run(
        [
            "bash",
            str(BIN / "launch-checker.sh"),
            "--raw-spec",
            str(raw_file),
            "--raw-spec-text",
            "AC-2: preserve idempotency",
            "--addendum-text",
            "SUPERVISOR-STANDING-SPEC",
            "--",
            "-p",
            "review",
        ],
        env=_launch_env(tmp_path),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "RAW SOURCE SPEC / ACCEPTANCE CRITERIA" in out
    assert "AC-1: must reject empty payload" in out
    assert "AC-2: preserve idempotency" in out
    assert out.index("RAW SOURCE SPEC / ACCEPTANCE CRITERIA") < out.index("SUPERVISOR-STANDING-SPEC")


def test_launch_checker_missing_raw_spec_file_exits_1(tmp_path):
    r = subprocess.run(
        [
            "bash",
            str(BIN / "launch-checker.sh"),
            "--raw-spec",
            str(tmp_path / "missing.md"),
            "--addendum-text",
            "spec",
            "--",
            "-p",
            "review",
        ],
        env=_launch_env(tmp_path),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 1
    assert "raw-spec file not found" in r.stderr


# --- 4. New qa/integration-seams sub-lens ---

def test_integration_seams_lens_exists_registered_and_loadable(tmp_path):
    lens_file = BIN / "lenses" / "qa" / "integration-seams.md"
    assert lens_file.is_file()
    router = (BIN / "lenses" / "qa" / "ROUTER.md").read_text(encoding="utf-8")
    reference = (ROOT / "docs" / "REFERENCE.md").read_text(encoding="utf-8")
    assert "integration-seams" in router and "integration-seams" in reference
    assert "qa/integration-seams" in ATT._known_lenses()
    r = subprocess.run(
        [
            "bash",
            str(BIN / "launch-checker.sh"),
            "--lens",
            "qa/integration-seams",
            "--addendum-text",
            "spec",
            "--",
            "-p",
            "review",
        ],
        env=_launch_env(tmp_path),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert "named lens 'qa/integration-seams'" in r.stdout
    assert "Mocked-boundary divergence" in r.stdout


# --- 5. review-attestation.py strict lens_coverage validation ---

def _sample_attestation(lens_coverage):
    return {
        "schema_version": 1,
        "task_id": "demo",
        "jira_key": "PROJ-1",
        "base_sha": "a" * 40,
        "checked_sha": "b" * 40,
        "verdict": "pass",
        "checker": {"harness": "pi", "provider": "amazon-bedrock", "model": "m"},
        "review_rounds": [
            {"number": 1, "verdict": "pass", "findings": [], "diagnostic": "", "lens_coverage": lens_coverage}
        ],
        "tests": ["pytest -q"],
        "reviewed_at": "2026-01-01T00:00:00Z",
    }


def test_review_attestation_validate_backward_compat_and_strict_lenses(tmp_path):
    empty = _sample_attestation({})
    assert ATT.validate(empty) == []
    assert any("non-empty lens_coverage" in e for e in ATT.validate(empty, strict_lenses=True))

    corrupt = _sample_attestation({"qa/coverage": "yes"})
    assert any("booleans" in e for e in ATT.validate(corrupt))

    false_val = _sample_attestation({"qa/coverage": False})
    assert ATT.validate(false_val) == []
    assert any("all be true" in e for e in ATT.validate(false_val, strict_lenses=True))

    unknown = _sample_attestation({"happy_path": True})
    assert ATT.validate(unknown) == []
    assert any("unknown lens name" in e for e in ATT.validate(unknown, strict_lenses=True))

    good = _sample_attestation({"qa/coverage": True, "qa/test-reality": True, "qa/integration-seams": True})
    assert ATT.validate(good) == []
    assert ATT.validate(good, strict_lenses=True) == []

    # CLI validate --strict-lenses
    f_empty = tmp_path / "empty.json"
    f_empty.write_text(json.dumps(empty), encoding="utf-8")
    f_good = tmp_path / "good.json"
    f_good.write_text(json.dumps(good), encoding="utf-8")
    r_compat = subprocess.run([sys.executable, str(BIN / "review-attestation.py"), "validate", str(f_empty)], capture_output=True, text=True)
    assert r_compat.returncode == 0
    r_strict_fail = subprocess.run([sys.executable, str(BIN / "review-attestation.py"), "validate", "--strict-lenses", str(f_empty)], capture_output=True, text=True)
    assert r_strict_fail.returncode == 2
    r_strict_ok = subprocess.run([sys.executable, str(BIN / "review-attestation.py"), "validate", "--strict-lenses", str(f_good)], capture_output=True, text=True)
    assert r_strict_ok.returncode == 0


def test_review_attestation_create_enforces_strict_lenses_by_default_with_opt_out(tmp_path):
    empty_report = tmp_path / "empty-round.md"
    empty_report.write_text(
        'prose\n```json\n{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{}}\n```\n',
        encoding="utf-8",
    )
    bad_lens_report = tmp_path / "bad-lens-round.md"
    bad_lens_report.write_text(
        'prose\n```json\n{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"boundary_edge":true}}\n```\n',
        encoding="utf-8",
    )
    good_report = tmp_path / "good-round.md"
    good_report.write_text(
        'prose\n```json\n{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"qa/coverage":true,"qa/test-reality":true}}\n```\n',
        encoding="utf-8",
    )
    base_cmd = [
        sys.executable,
        str(BIN / "review-attestation.py"),
        "create",
        "--task", "demo",
        "--jira-key", "PROJ-1",
        "--base-sha", "a" * 40,
        "--checked-sha", "b" * 40,
        "--checker-harness", "pi",
        "--checker-provider", "amazon-bedrock",
        "--checker-model", "m",
    ]
    r1 = subprocess.run([*base_cmd, "--round-output", f"1:{empty_report}", "--out", str(tmp_path / "a1.json")], capture_output=True, text=True)
    assert r1.returncode == 2 and "non-empty lens_coverage" in r1.stderr

    r2 = subprocess.run([*base_cmd, "--round-output", f"1:{bad_lens_report}", "--out", str(tmp_path / "a2.json")], capture_output=True, text=True)
    assert r2.returncode == 2 and "unknown lens name" in r2.stderr

    r3 = subprocess.run([*base_cmd, "--allow-empty-lenses", "--round-output", f"1:{empty_report}", "--out", str(tmp_path / "a3.json")], capture_output=True, text=True)
    assert r3.returncode == 0, r3.stderr

    r4 = subprocess.run([*base_cmd, "--round-output", f"1:{good_report}", "--out", str(tmp_path / "a4.json")], capture_output=True, text=True)
    assert r4.returncode == 0, r4.stderr


def test_architecture_lenses_exist_registered_and_loadable(tmp_path):
    router = (BIN / "lenses" / "architecture" / "ROUTER.md").read_text(encoding="utf-8")
    reference = (ROOT / "docs" / "REFERENCE.md").read_text(encoding="utf-8")
    assert (BIN / "lenses" / "architecture" / "coupling.md").is_file()
    assert (BIN / "lenses" / "architecture" / "boundaries.md").is_file()
    assert "coupling" in router and "boundaries" in router
    assert "architecture" in reference and "coupling" in reference and "boundaries" in reference
    known = ATT._known_lenses()
    assert "architecture/coupling" in known and "architecture/boundaries" in known
    r = subprocess.run(
        [
            "bash",
            str(BIN / "launch-checker.sh"),
            "--lens",
            "architecture/coupling,architecture/boundaries",
            "--addendum-text",
            "spec",
            "--",
            "-p",
            "review",
        ],
        env=_launch_env(tmp_path),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert "named lens 'architecture/coupling'" in r.stdout
    assert "named lens 'architecture/boundaries'" in r.stdout


def test_checker_prompt_reachability_and_test_reality_sharp_rules():
    cp = (BIN / "checker-prompt.md").read_text(encoding="utf-8")
    sp = (BIN / "supervisor-prompt.md").read_text(encoding="utf-8")
    tr = (BIN / "lenses" / "qa" / "test-reality.md").read_text(encoding="utf-8")
    assert "UNTRUSTED INPUT BOUNDARY" in cp and "refuted by guard at" in cp and "redteam/*" in cp
    assert "REACHABILITY RULE" in sp and "refuted by guard at" in sp
    assert "Formula repetition" in tr and "Test-only production surface" in tr and "Testing the past" in tr
