"""Strict `claim-ledger.py status --json` + invalid-mode behaviour. Hermetic temp ledgers only."""
import json, os, pathlib, subprocess, sys
import pytest

CLI = pathlib.Path(__file__).resolve().parent.parent / "bin" / "claim-ledger.py"


def run(*a, ledger, mode=None, cwd=None):
    env = dict(os.environ, SM_CLAIM_LEDGER=str(ledger))
    env.pop("SM_TEAM_MODE", None)
    if mode is not None:
        env["SM_TEAM_MODE"] = mode
    return subprocess.run([sys.executable, str(CLI), *a], env=env, cwd=cwd, capture_output=True, text=True)


def test_status_json_fields_no_token(tmp_path):
    led = tmp_path / "c.jsonl"
    out = run("claim", "--task-id", "a", "--owner", "full owner x=y", "--scope", "symbol:S=replace", ledger=led)
    tok = out.stdout.split("token=")[1].strip()
    p = run("status", "--json", ledger=led)
    assert p.returncode == 0 and tok not in p.stdout
    c = json.loads(p.stdout)["claims"]
    assert len(c) == 1 and c[0]["owner"] == "full owner x=y" and c[0]["task_id"] == "a"
    assert c[0]["scope"] == "symbol:S" and c[0]["operation"] == "replace" and "token" not in c[0]


def test_status_json_empty_and_missing(tmp_path):
    p = run("status", "--json", ledger=tmp_path / "none.jsonl")
    assert p.returncode == 0 and json.loads(p.stdout) == {"claims": []}


def _claim(task="a", owner="o", tok="a" * 32):
    return json.dumps({"ev": "claimed", "task_id": task, "owner": owner, "token": tok, "ts": "1"})


@pytest.mark.parametrize("lines", [
    ["{bad"],
    [_claim(), _claim(owner="o2")],
    [_claim(), json.dumps({"ev": "released", "task_id": "a", "owner": "zz"})],
    [json.dumps({"ev": "released", "task_id": "a", "owner": "o"})],
    [_claim(tok="short")],
    [_claim(task="../x")],
    [json.dumps({"ev": "stolen", "task_id": "a", "owner": "o", "token": "b" * 32, "reason": " "})],
])
@pytest.mark.parametrize("mode", [None, "1"])
def test_status_json_strict_even_without_team_mode(tmp_path, lines, mode):
    led = tmp_path / "c.jsonl"
    led.write_text("\n".join(lines) + "\n")
    p = run("status", "--json", ledger=led, mode=mode)
    assert p.returncode == 3 and "UNKNOWN" in p.stderr and p.stdout == ""


def test_status_json_broken_symlink_and_enotdir_and_dir(tmp_path):
    (tmp_path / "ln").symlink_to(tmp_path / "gone")
    (tmp_path / "f").write_text("x")
    (tmp_path / "d").mkdir()
    for led in (tmp_path / "ln", tmp_path / "f" / "c.jsonl", tmp_path / "d"):
        p = run("status", "--json", ledger=led)
        assert p.returncode == 3 and p.stdout == "", (led, p.stderr)


def test_invalid_mode_rejected_before_mutation(tmp_path):
    led = tmp_path / "c.jsonl"
    p = run("claim", "--task-id", "a", "--owner", "o", ledger=led, mode="typo")
    assert p.returncode == 2 and not led.exists()
    p = run("status", "--json", ledger=led, mode="typo")
    assert p.returncode == 2


def test_default_path_uses_cwd_repo_absolute(tmp_path):
    repo = tmp_path / "r"; repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env = dict(os.environ); env.pop("SM_CLAIM_LEDGER", None); env.pop("SM_LOOP_STATE", None)
    sub = repo / "sub"; sub.mkdir()
    subprocess.run([sys.executable, str(CLI), "claim", "--task-id", "a", "--owner", "o"], cwd=sub, env=env, check=True, capture_output=True)
    assert (repo / ".secondmate" / "claims.jsonl").exists()
    p = subprocess.run([sys.executable, str(CLI), "status", "--json"], cwd=repo, env=env, capture_output=True, text=True)
    assert json.loads(p.stdout)["claims"][0]["task_id"] == "a"


def test_json_outside_git_without_ledger_is_unknown(tmp_path):
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(tmp_path)); env.pop("SM_CLAIM_LEDGER", None); env.pop("SM_LOOP_STATE", None)
    env.pop("SM_TEAM_MODE", None)
    p = subprocess.run([sys.executable, str(CLI), "status", "--json"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert p.returncode == 3 and p.stdout == ""
