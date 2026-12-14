"""launch-checker.sh tier behaviour, via subprocess -- hermetic: temp config only, never the real ~/.config."""
import json
import pathlib
import re
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "launch-checker.sh"
ARN = "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/{}"
CONFIG = {
    "version": 1,
    "models": {
        "sf": {"profile": ARN.format("sf"), "family": "anthropic", "class": "frontier"},
        "so": {"profile": ARN.format("so"), "family": "qwen", "class": "open"},
        "sm": {"profile": ARN.format("sm"), "family": "zai", "class": "open"},
        "sl": {"profile": ARN.format("sl"), "family": "anthropic", "class": "light"},
    },
    "tiers": {
        "critical": {"maker": "sm", "checker": "sf"},
        "normal": {"maker": "sm", "checker": "so"},
        "light": {"maker": "sm", "checker": "sl"},
    },
}


def prepare(monkeypatch, tmp_path, dryrun=True, write_config=True):
    """Point SM_MODELS_CONFIG at a temp file (unwritten if write_config=False) and scrub override env."""
    path = tmp_path / "models.json"
    if write_config:
        path.write_text(json.dumps(CONFIG), encoding="utf-8")
    monkeypatch.setenv("SM_MODELS_CONFIG", str(path))
    for var in ("SM_CHECKER_MODEL", "SM_MAKER_MODEL", "SM_MODEL_OVERRIDE_LOG", "SM_CHECKER_DRYRUN"):
        monkeypatch.delenv(var, raising=False)
    if dryrun:
        monkeypatch.setenv("SM_CHECKER_DRYRUN", "1")


def run(*args):
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True)


def checker_model(result):
    """The value of the harness --model arg: the line right after 'ARG: --model'."""
    lines = result.stdout.splitlines()
    for i, line in enumerate(lines[:-1]):
        if line == "ARG: --model":
            return lines[i + 1][len("ARG: "):]
    raise AssertionError("no ARG: --model pair in output:\n" + result.stdout)


def test_selfcheck(monkeypatch, tmp_path):
    prepare(monkeypatch, tmp_path, dryrun=False)
    r = run("--selfcheck")
    assert r.returncode == 0 and r.stdout.endswith("ok\n")


def test_default_tier_uses_normal_checker(monkeypatch, tmp_path):
    prepare(monkeypatch, tmp_path)
    r = run("--addendum-text", "spec", "--", "-p", "q")
    assert r.returncode == 0 and checker_model(r).endswith("/so")


def test_tier_critical_uses_frontier_checker(monkeypatch, tmp_path):
    prepare(monkeypatch, tmp_path)
    r = run("--addendum-text", "spec", "--tier", "critical", "--", "-p", "q")
    assert r.returncode == 0 and checker_model(r).endswith("/sf")


def test_model_flag_overrides_tier(monkeypatch, tmp_path):
    prepare(monkeypatch, tmp_path)
    r = run("--addendum-text", "spec", "--model", "sl", "--", "-p", "q")
    assert r.returncode == 0 and checker_model(r).endswith("/sl")


def test_env_beats_tier_and_flag_beats_env(monkeypatch, tmp_path):
    prepare(monkeypatch, tmp_path)
    monkeypatch.setenv("SM_CHECKER_MODEL", "sl")
    r = run("--addendum-text", "spec", "--", "-p", "q")
    assert r.returncode == 0 and checker_model(r).endswith("/sl")
    r = run("--addendum-text", "spec", "--model", "so", "--", "-p", "q")
    assert r.returncode == 0 and checker_model(r).endswith("/so")


def test_critical_light_checker_refused(monkeypatch, tmp_path):
    prepare(monkeypatch, tmp_path)  # dry-run must NOT bypass the rule
    r = run("--addendum-text", "spec", "--tier", "critical", "--model", "sl", "--", "-p", "q")
    assert r.returncode == 2 and "frontier" in r.stderr


def test_allow_light_checker_needs_reason(monkeypatch, tmp_path):
    prepare(monkeypatch, tmp_path)
    r = run("--addendum-text", "spec", "--tier", "critical", "--model", "sl",
            "--allow-light-checker", "--", "-p", "q")
    assert r.returncode == 2


def test_allow_light_checker_with_reason_logs_override(monkeypatch, tmp_path):
    prepare(monkeypatch, tmp_path, dryrun=False)
    log = tmp_path / "log.jsonl"
    monkeypatch.setenv("SM_MODEL_OVERRIDE_LOG", str(log))
    monkeypatch.setenv("SM_CHECKER_HARNESS", "no-such-harness-xyz")  # harness absent: exit 3, not refusal
    r = run("--addendum-text", "spec", "--tier", "critical", "--model", "sl",
            "--allow-light-checker", "--reason", "test", "--", "-p", "q")
    assert r.returncode == 3 and "SM_NO_CHECKER_HARNESS" in r.stderr
    lines = log.read_text().strip().splitlines()
    assert len(lines) == 1  # exactly one JSON line, logged during resolve
    rec = json.loads(lines[0])
    assert set(rec) == {"ts", "tier", "checker", "class", "reason", "maker"}
    assert rec["class"] == "light" and rec["tier"] == "critical"
    assert rec["checker"].endswith("/sl") and rec["maker"].endswith("/sm")


def test_missing_config_points_at_example(monkeypatch, tmp_path):
    prepare(monkeypatch, tmp_path, write_config=False)
    r = run("--addendum-text", "spec", "--", "-p", "q")
    assert r.returncode == 2 and "models.example.json" in r.stderr


def prepare_passthrough(monkeypatch, tmp_path):
    """prepare() plus explicitly-empty SM_CHECKER_MODEL/SM_MAKER_MODEL, exactly as the launcher's selfcheck does."""
    prepare(monkeypatch, tmp_path)
    monkeypatch.setenv("SM_CHECKER_MODEL", "")
    monkeypatch.setenv("SM_MAKER_MODEL", "")


def test_passthrough_model_is_refused(monkeypatch, tmp_path):
    prepare_passthrough(monkeypatch, tmp_path)
    r = run("--addendum-text", "spec", "--", "--model", "foo", "-p", "q")
    assert r.returncode == 2
    assert "--model" in r.stderr and "--allow-model-override" in r.stderr


def test_passthrough_provider_eq_form_is_refused(monkeypatch, tmp_path):
    prepare_passthrough(monkeypatch, tmp_path)
    r = run("--addendum-text", "spec", "--", "--provider=foo", "-p", "q")
    assert r.returncode == 2


def test_override_without_reason_is_refused(monkeypatch, tmp_path):
    prepare_passthrough(monkeypatch, tmp_path)
    r = run("--allow-model-override", "--addendum-text", "spec", "--", "--model", "foo", "-p", "q")
    assert r.returncode == 2 and "--reason" in r.stderr


def test_override_with_reason_is_allowed_and_logged(monkeypatch, tmp_path):
    prepare_passthrough(monkeypatch, tmp_path)
    log = tmp_path / "ov.jsonl"
    monkeypatch.setenv("SM_MODEL_OVERRIDE_LOG", str(log))
    r = run("--allow-model-override", "--reason", "selfcheck",
            "--addendum-text", "spec", "--", "--model", "foo", "-p", "q")
    assert r.returncode == 0  # dry-run prints the assembled command
    assert "passthrough model override" in r.stderr  # warning goes to stderr
    lines = log.read_text().strip().splitlines()
    assert len(lines) == 1  # exactly one JSON line appended
    rec = json.loads(lines[0])
    assert set(rec) == {"ts", "event", "tier", "reason", "args"}
    assert rec["event"] == "passthrough-model-override"
    assert rec["reason"] == "selfcheck"
    assert rec["args"] == ["--model"]


def test_plain_run_unchanged(monkeypatch, tmp_path):
    prepare_passthrough(monkeypatch, tmp_path)
    r = run("--addendum-text", "spec", "--", "-p", "q")
    assert r.returncode == 0 and checker_model(r).endswith("/so")
    assert "refused" not in r.stderr and "override" not in r.stderr  # no guard noise


def test_no_real_account_id_in_script():
    text = SCRIPT.read_text(encoding="utf-8")
    reals = [m for m in re.findall(r"\b\d{12}\b", text) if m != "000000000000"]
    assert not reals, reals
