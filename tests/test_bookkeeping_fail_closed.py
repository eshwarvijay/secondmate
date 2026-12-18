"""Fail-closed bookkeeping regressions: real CLIs against temp dirs only (no live resources)."""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
from unittest import mock

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"


def run(script, args, cwd, env, inp=None):
    return subprocess.run([sys.executable, str(BIN / script), *args], cwd=str(cwd), env=env,
                          input=inp, capture_output=True, text=True)


def env_for(tmp, **extra):
    e = {k: v for k, v in os.environ.items() if not k.startswith("SM_")}
    e.update(SM_HOLD_LEDGER=str(tmp / "decisions.jsonl"), SM_TEAM_EVENTS_DIR=str(tmp / "events"))
    e.update(extra)
    return e


def _hold(ts="2026-01-01T00:00:00"):
    return {"ev": "hold", "id": "d", "ts": ts, "task": "b", "q": "q",
            "batch": [{"task_id": "t", "checked_sha": "abc", "digest": "x"},
                      {"task_id": "u", "checked_sha": "def", "digest": "y"}]}


def _ledger(tmp, *recs):
    (tmp / "decisions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))


def check(tmp, env):
    return run("hold.py", ["check-merge", "--id", "d", "--sha", "abc", "--task", "t"], tmp, env)


@pytest.mark.parametrize("team", ["1", None])
@pytest.mark.parametrize("ans,ok", [
    ({"approved": ["t"], "rejected": ["u"]}, True),
    ({"approved": ["t"], "rejected": ["t", "u"]}, False),   # overlap
    ({"approved": ["t"], "rejected": []}, False),           # incomplete
    ({"approved": ["t", "t"], "rejected": ["u"]}, False),   # duplicate
    ({"approved": ["t", "zz"], "rejected": ["u"]}, False),  # unknown
    ({"a": "yes", "approved": ["t"], "rejected": ["u"]}, False),  # mixed shape
    ({"a": "yes"}, False),                                  # wrong shape for batch
])
def test_batch_answer_classification(tmp_path, team, ans, ok):
    _ledger(tmp_path, _hold(), {"ev": "answer", "id": "d", "ts": "2026-01-02T00:00:00", **ans})
    env = env_for(tmp_path, **({"SM_TEAM_MODE": team} if team else {}))
    assert (check(tmp_path, env).returncode == 0) is ok


def test_team_corrupt_newer_history_does_not_fall_back_to_old_approval(tmp_path):
    _ledger(tmp_path, _hold(), {"ev": "answer", "id": "d", "approved": ["t"], "rejected": ["u"]})
    ev = tmp_path / "events" / "hold"
    ev.mkdir(parents=True)
    (ev / "zzzz.json").write_text("{not json")
    r = check(tmp_path, env_for(tmp_path, SM_TEAM_MODE="1"))
    assert r.returncode != 0


@pytest.mark.parametrize("kind", ["broken_symlink", "enotdir"])
def test_legacy_ledger_blind_spots_refuse(tmp_path, kind):
    if kind == "broken_symlink":
        os.symlink(str(tmp_path / "nowhere"), str(tmp_path / "decisions.jsonl"))
        env = env_for(tmp_path)
    else:
        (tmp_path / "f").write_text("")
        env = env_for(tmp_path, SM_HOLD_LEDGER=str(tmp_path / "f" / "decisions.jsonl"))
    assert run("hold.py", ["open"], tmp_path, env).returncode != 0
    assert check(tmp_path, env).returncode != 0


def test_absent_ledger_still_empty(tmp_path):
    assert run("hold.py", ["open"], tmp_path, env_for(tmp_path)).returncode == 0


def test_events_dir_is_file_refuses(tmp_path):
    (tmp_path / "events").write_text("x")
    r = run("hold.py", ["open"], tmp_path, env_for(tmp_path, SM_TEAM_MODE="1"))
    assert r.returncode != 0


def test_scandir_permission_error_is_not_empty_history(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("te_under_test", BIN / "team-events.py")
    te = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(te)
    (tmp_path / "events" / "hold").mkdir(parents=True)
    monkeypatch.setenv("SM_TEAM_EVENTS_DIR", str(tmp_path / "events"))
    with mock.patch("os.scandir", side_effect=PermissionError("denied")):
        with pytest.raises(te.TeamEventError):
            te.iter_events("hold", strict=True)
        recs, bad = te.iter_events("hold", strict=False)
    assert recs == [] and bad == 1


def test_invalid_mode_rejects_before_writes_hold(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    env = env_for(work, SM_TEAM_MODE="typo", SM_HOLD_LEDGER=str(work / "sub" / "decisions.jsonl"))
    r = run("hold.py", ["hold", "--task", "t", "--q", "q"], work, env)
    assert r.returncode != 0 and "invalid SM_TEAM_MODE" in r.stderr
    assert list(work.iterdir()) == []


def test_invalid_mode_rejects_before_writes_audit_log(tmp_path):
    env = env_for(tmp_path, SM_TEAM_MODE="typo", SM_AUDIT_DIR=str(tmp_path / "audit"))
    body = tmp_path / "body.md"
    body.write_text("body")
    r = run("audit-log.py", ["add", "--type", "flow", "--task", "t", "--date", "2026-01-01",
                             "--title", "T", "--body-file", str(body)], tmp_path, env)
    assert r.returncode != 0
    assert not (tmp_path / "audit").exists()


def test_verdict_team_event_failure_never_passes(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    env = env_for(tmp_path, SM_TEAM_MODE="1", SM_TEAM_EVENTS_DIR=str(blocker / "events"))
    envelope = {"verdict": "pass", "findings": [], "lens_coverage": {"a/x": {"status": "covered"}}}
    text = "ok\n```json\n" + json.dumps(envelope) + "\n```\n"
    r = run("verdict.py", ["--lenses", "a/x"], tmp_path, env, inp=text)
    assert r.returncode != 0 and "pass" not in r.stdout and "event write failed" in r.stderr
