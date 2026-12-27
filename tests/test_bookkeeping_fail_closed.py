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


@pytest.mark.parametrize("command", ["add", "migrate", "reindex"])
def test_direct_audit_writers_validate_mode_before_any_write(tmp_path, monkeypatch, command):
    import io
    from types import SimpleNamespace
    work = tmp_path / "work"; work.mkdir()
    body = tmp_path / "legacy.md"
    body.write_text("## 2026-01-01 — t\n\nbody\n")
    monkeypatch.chdir(work)
    monkeypatch.setenv("SM_TEAM_MODE", "typo")
    monkeypatch.setenv("SM_AUDIT_DIR", str(work / "audit"))
    monkeypatch.setattr(sys, "stdin", io.StringIO("body\n"))
    spec = importlib.util.spec_from_file_location("audit_direct_mode", BIN / "audit-log.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    args = SimpleNamespace(type="flow", task="t", date="2026-01-01", title="t",
                           body_file=None, force=False, file=str(body))
    with pytest.raises(SystemExit, match="invalid SM_TEAM_MODE"):
        getattr(mod, "cmd_" + command)(args)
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


# ---------------------------------------------------------------- round 2: encoding / mode / ancestors
def _load_te(name="te_r2"):
    spec = importlib.util.spec_from_file_location(name, BIN / "team-events.py")
    te = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(te)
    return te


def _approved_ledger_with_corrupt_byte(tmp):
    """An otherwise-VALID hold + approving answer whose harmless 'note' field holds invalid UTF-8
    (with errors=replace this parses as a fully valid approval; it is NOT merely invalid JSON)."""
    ans = {"ev": "answer", "id": "d", "ts": "2026-01-02T00:00:00", "approved": ["t"], "rejected": ["u"],
           "note": "XXBADXX"}
    data = (json.dumps(_hold()) + "\n").encode() + (json.dumps(ans) + "\n").encode().replace(b"XXBADXX", b"a\xffb")
    (tmp / "decisions.jsonl").write_bytes(data)
    with pytest.raises(UnicodeDecodeError):
        data.decode("utf-8")
    json.loads(data.splitlines()[1].decode("utf-8", errors="replace"))   # valid JSON once replaced


def test_team_refuses_invalid_utf8_inside_valid_record_but_legacy_tolerates(tmp_path):
    _approved_ledger_with_corrupt_byte(tmp_path)
    r = check(tmp_path, env_for(tmp_path, SM_TEAM_MODE="1"))
    assert r.returncode != 0 and "UTF-8" in r.stderr
    assert run("hold.py", ["open"], tmp_path, env_for(tmp_path, SM_TEAM_MODE="1")).returncode != 0
    # legacy tolerant mode preserved: replacement char, record still parses, approval honored
    assert check(tmp_path, env_for(tmp_path)).returncode == 0


@pytest.mark.parametrize("cmd", [["write", "--kind", "metrics"], ["read", "--kind", "metrics"],
                                 ["read", "--kind", "metrics", "--events-only", "--lenient"]])
def test_team_events_cli_rejects_invalid_mode_before_touching_fs(tmp_path, cmd):
    work = tmp_path / "w"
    work.mkdir()
    env = env_for(work, SM_TEAM_MODE="typo", SM_TEAM_EVENTS_DIR=str(work / "sub" / "events"))
    r = run("team-events.py", cmd, work, env, inp='{"a": 1}')
    assert r.returncode == 2 and "invalid SM_TEAM_MODE" in r.stderr and r.stdout == ""
    assert list(work.iterdir()) == []


def test_write_event_api_rejects_invalid_mode(tmp_path, monkeypatch):
    te = _load_te()
    monkeypatch.setenv("SM_TEAM_EVENTS_DIR", str(tmp_path / "events"))
    monkeypatch.setenv("SM_TEAM_MODE", "typo")
    with pytest.raises(te.TeamEventError):
        te.write_event("metrics", {"a": 1})
    assert not (tmp_path / "events").exists()
    monkeypatch.setenv("SM_TEAM_MODE", "1")
    assert te.write_event("metrics", {"a": 1}).exists()


def test_verdict_invalid_mode_without_lenses_never_passes(tmp_path):
    envelope = {"verdict": "pass", "findings": []}
    text = "ok\n```json\n" + json.dumps(envelope) + "\n```\n"
    r = run("verdict.py", [], tmp_path, env_for(tmp_path, SM_TEAM_MODE="typo"), inp=text)
    assert r.returncode != 0 and "pass" not in r.stdout and "invalid SM_TEAM_MODE" in r.stderr
    assert run("verdict.py", [], tmp_path, env_for(tmp_path), inp=text).stdout.strip() == "pass"


def test_selfchecks_are_hermetic_against_ambient_invalid_mode(tmp_path):
    env = env_for(tmp_path, SM_TEAM_MODE="typo")
    for script in ("team-events.py", "verdict.py", "hold.py"):
        r = run(script, ["selfcheck"], ROOT, env)   # verdict selfcheck needs a git cwd
        assert r.returncode == 0, (script, r.stderr[-500:])


@pytest.mark.parametrize("strict", [True, False])
def test_read_legacy_jsonl_blind_spots(tmp_path, strict, capsys):
    te = _load_te()
    good = json.dumps({"ev": "x"}) + "\n"
    (tmp_path / "bad.jsonl").write_bytes(good.encode() + b'{"a": "x\xff"}\n')
    os.symlink(str(tmp_path / "nowhere"), str(tmp_path / "broken.jsonl"))
    (tmp_path / "f").write_text("")
    os.symlink(str(tmp_path / "gone"), str(tmp_path / "brokendir"))
    paths = [tmp_path / "bad.jsonl", tmp_path / "broken.jsonl", tmp_path / "f" / "x.jsonl",
             tmp_path / "brokendir" / "x.jsonl"]
    for p in paths:
        if strict:
            with pytest.raises(te.TeamEventError):
                te.read_legacy_jsonl(p, strict=True)
        else:
            recs, bad = te.read_legacy_jsonl(p, strict=False)
            assert bad >= 1 and all(r.get("a") is None for r in recs)
    # clean absence (even under missing ordinary dirs) stays empty
    assert te.read_legacy_jsonl(tmp_path / "no" / "such" / "x.jsonl", strict=strict) == ([], 0)


def test_valid_ancestor_symlink_is_not_a_blind_spot(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    os.symlink(str(real), str(tmp_path / "link"))
    te = _load_te()
    assert te.path_state(tmp_path / "link" / "a" / "b") == "absent"
    # CLI: events root and ledger under a valid ancestor symlink: clean absence, approval honored
    _ledger(real, _hold(), {"ev": "answer", "id": "d", "approved": ["t"], "rejected": ["u"]})
    env = env_for(tmp_path, SM_TEAM_MODE="1", SM_HOLD_LEDGER=str(tmp_path / "link" / "decisions.jsonl"),
                  SM_TEAM_EVENTS_DIR=str(tmp_path / "link" / "sub" / "events"))
    assert check(tmp_path, env).returncode == 0


def test_events_root_under_broken_ancestor_refuses_cli(tmp_path):
    os.symlink(str(tmp_path / "gone"), str(tmp_path / "broken"))
    _ledger(tmp_path, _hold(), {"ev": "answer", "id": "d", "approved": ["t"], "rejected": ["u"]})
    env = env_for(tmp_path, SM_TEAM_MODE="1", SM_TEAM_EVENTS_DIR=str(tmp_path / "broken" / "events"))
    assert check(tmp_path, env_for(tmp_path, SM_TEAM_MODE="1")).returncode == 0   # control
    r = check(tmp_path, env)
    assert r.returncode != 0 and "broken symlink" in r.stderr
    assert run("hold.py", ["open"], tmp_path, env).returncode != 0
    r = run("team-events.py", ["read", "--kind", "hold", "--events-only"], tmp_path, env)
    assert r.returncode == 1 and r.stdout == ""
    r = run("team-events.py", ["write", "--kind", "hold"], tmp_path, env, inp="{}")
    assert r.returncode == 1
    assert os.path.islink(str(tmp_path / "broken")) and not (tmp_path / "gone").exists()


@pytest.mark.parametrize("team", ["1", None])
def test_hold_ledger_under_broken_ancestor_refuses_cli(tmp_path, team):
    os.symlink(str(tmp_path / "gone"), str(tmp_path / "broken"))
    env = env_for(tmp_path, SM_HOLD_LEDGER=str(tmp_path / "broken" / "decisions.jsonl"),
                  **({"SM_TEAM_MODE": team} if team else {}))
    assert run("hold.py", ["open"], tmp_path, env).returncode != 0
    assert check(tmp_path, env).returncode != 0


def test_events_root_under_broken_ancestor_mocked_api(tmp_path, monkeypatch):
    te = _load_te()
    os.symlink(str(tmp_path / "gone"), str(tmp_path / "broken"))
    monkeypatch.setenv("SM_TEAM_EVENTS_DIR", str(tmp_path / "broken" / "events"))
    with pytest.raises(te.TeamEventError):
        te.iter_events("hold", strict=True)
    recs, bad = te.iter_events("hold", strict=False)
    assert recs == [] and bad == 1
    with pytest.raises(te.TeamEventError):
        te.write_event("hold", {"a": 1})
    # ordinary missing directories remain clean absence
    monkeypatch.setenv("SM_TEAM_EVENTS_DIR", str(tmp_path / "m1" / "m2" / "events"))
    assert te.iter_events("hold", strict=True) == ([], 0)
