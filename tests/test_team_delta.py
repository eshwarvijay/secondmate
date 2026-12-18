"""Object-backed team bookkeeping exemptions; real Git, no network or runtime resources."""
import json
import os
import pathlib
import subprocess
import sys

import pytest
from conftest import ROOT


def git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "t@x"}
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=True).stdout.strip()


def cli(repo, *args, team="1"):
    return subprocess.run([sys.executable, str(ROOT / "bin/ledger-lock.py"), *args], cwd=repo,
                          capture_output=True, text=True, env={**os.environ, "SM_TEAM_MODE": team})


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "code.py").write_text("base\n")
    (tmp_path / "audit").mkdir()
    (tmp_path / "audit/metrics.jsonl").write_text('{"n":0}\n')
    git(tmp_path, "add", "."); git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def event(repo, path="audit/events/metrics/unique-id.json"):
    p = repo / path; p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"event_kind": p.parent.name, "event_id": p.stem, "n": 1}) + "\n")
    return p


def delta(repo, base="main", head="HEAD"):
    return cli(repo, "verify-new-delta", "--repo", str(repo), "--base", base, "--head", head)


def commit(repo):
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "audit: ledgers test")


def test_new_regular_event_is_allowed_but_frozen_aggregates_are_not(repo):
    git(repo, "checkout", "-qb", "task")
    event(repo); commit(repo)
    assert delta(repo).returncode == 0
    (repo / "audit/metrics.jsonl").write_text('{"n":0}\n{"n":1}\n')
    assert cli(repo, "dirt", "--repo", str(repo)).returncode == 1
    assert cli(repo, "dirt", "--repo", str(repo), team="0").returncode == 0
    commit(repo)
    assert delta(repo).returncode == 1


@pytest.mark.parametrize("mutation", ["rewrite", "delete", "executable", "symlink", "corrupt", "metadata", "code"])
def test_object_delta_refuses_mutations_and_nonregular_records(repo, mutation):
    p = event(repo); commit(repo)
    git(repo, "checkout", "-qb", "task")
    if mutation == "rewrite":
        p.write_text(p.read_text().replace('"n": 1', '"n": 2'))
    elif mutation == "delete":
        p.unlink()
    elif mutation == "executable":
        p = event(repo, "audit/events/metrics/new-id.json"); p.chmod(0o755)
    elif mutation == "symlink":
        p = repo / "audit/events/metrics/new-id.json"; p.symlink_to("unique-id.json")
    elif mutation == "corrupt":
        event(repo, "audit/events/metrics/new-id.json").write_text("{broken\n")
    elif mutation == "metadata":
        event(repo, "audit/events/metrics/new-id.json").write_text('{"event_kind":"metrics","event_id":"wrong"}\n')
    else:
        (repo / "code.py").write_text("unreviewed\n")
    commit(repo)
    assert delta(repo).returncode == 1


@pytest.mark.parametrize("path", ["audit/events/Metrics/id.json", "audit/events/metrics/.id.json", "audit/events/metrics/a.b.json", "audit/events/metrics/sub/id.json", "audit/events/metrics/id.json.lock"])
def test_path_lookalikes_are_never_bookkeeping_exemptions(repo, path):
    git(repo, "checkout", "-qb", "task")
    event(repo, path); commit(repo)
    assert delta(repo).returncode == 1


def test_git_query_error_and_invalid_mode_are_not_empty_delta(repo):
    assert delta(repo, base="missing-ref").returncode == 3
    r = cli(repo, "dirt", "--repo", str(repo), team="typo")
    assert r.returncode == 2 and "invalid SM_TEAM_MODE" in r.stderr


def test_team_gate_uses_forkpoint_not_new_upstream_files(repo, tmp_path):
    wt = tmp_path.parent / (tmp_path.name + "-maker")
    git(repo, "worktree", "add", "-qb", "task", str(wt), "main")
    (wt / "task.py").write_text("reviewed\n"); commit(wt)
    sha = git(wt, "rev-parse", "HEAD")
    (repo / "unrelated.py").write_text("upstream\n"); commit(repo)
    r = subprocess.run(["bash", str(ROOT / "bin/verify-gate.sh"), "--worktree", str(wt), "--base", "main",
                        "--checked-sha", sha, "--allow", "task.py"], capture_output=True, text=True,
                       env={**os.environ, "SM_TEAM_MODE": "1"})
    assert r.returncode == 0 and "scope-ok" in r.stdout, (r.stdout, r.stderr)
