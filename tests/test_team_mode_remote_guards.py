"""Invalid team mode must not reach even read-only remote-query helpers (all probes fake)."""
import importlib.util
import os
from pathlib import Path
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1] / "bin"


@pytest.mark.parametrize("mode", ["typo", "2", "true"])
@pytest.mark.parametrize("tool", ["teardown-check.sh", "scope-overlap.py"])
def test_invalid_mode_cli_refuses_before_any_query(tmp_path, mode, tool):
    fake = tmp_path / "fakebin"
    fake.mkdir()
    calls = tmp_path / "calls"
    for name in ("git", "gh", "herdr"):
        executable = fake / name
        executable.write_text("#!/bin/sh\nprintf '%s\\n' \"$0 $*\" >> " + shlex.quote(str(calls)) + "\nexit 97\n")
        executable.chmod(0o755)
    env = {**os.environ, "PATH": str(fake) + os.pathsep + os.environ["PATH"], "SM_TEAM_MODE": mode,
           "PYTHONDONTWRITEBYTECODE": "1"}
    if tool.endswith(".sh"):
        cmd = ["bash", str(BIN / tool), "--repo", str(tmp_path), "--task-id", "t"]
    else:
        cmd = [sys.executable, str(BIN / tool), "--repo", "test/repo", "--scope", "file:x=add"]
    result = subprocess.run(cmd, cwd=tmp_path, env=env, text=True, capture_output=True)
    assert result.returncode == 2 and "invalid SM_TEAM_MODE" in result.stderr, result.stdout + result.stderr
    assert not calls.exists(), "invalid mode reached a Git/remote query"


def scope_module():
    spec = importlib.util.spec_from_file_location("scope_overlap_remote_guard", BIN / "scope-overlap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("mode", ["typo", "2", "true"])
def test_invalid_mode_direct_scope_fetch_does_not_query(monkeypatch, mode):
    module = scope_module()
    monkeypatch.setenv("SM_TEAM_MODE", mode)
    def forbidden(*args, **kwargs):
        pytest.fail("invalid mode reached subprocess.run")
    monkeypatch.setattr(module.subprocess, "run", forbidden)
    with pytest.raises(ValueError, match="invalid SM_TEAM_MODE"):
        module.fetch_prs("test/repo", 200)


@pytest.mark.parametrize("mode", [None, "", "0", "1"])
def test_valid_modes_keep_direct_scope_query(monkeypatch, mode):
    module = scope_module()
    if mode is None:
        monkeypatch.delenv("SM_TEAM_MODE", raising=False)
    else:
        monkeypatch.setenv("SM_TEAM_MODE", mode)
    calls = []
    def query(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")
    monkeypatch.setattr(module.subprocess, "run", query)
    assert module.fetch_prs("test/repo", 200) == []
    assert len(calls) == 1
