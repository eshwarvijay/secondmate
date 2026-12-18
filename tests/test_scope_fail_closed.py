"""Hermetic CLI regressions: teardown claim query runs from --repo; scope enumerates nested untracked
files, char classes never cross '/', malformed globs fail closed. Temp fixtures only."""
import os, subprocess, sys
import pytest
from test_team_evidence import BIN, git, run, repo  # noqa: F401


def drift(d, *allow, base="main"):
    a = [x for p in allow for x in ("--allow", p)]
    return run([sys.executable, BIN / "scope-drift.py", "--worktree", d, "--base", base, *a])


def test_teardown_from_outside_repo_sees_default_claim(repo, tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("SM_CLAIM_LEDGER", "SM_LOOP_STATE")}
    env.update(PYTHONDONTWRITEBYTECODE="1", HERDR_ENV="")
    r = subprocess.run([sys.executable, BIN / "claim-ledger.py", "claim", "--task-id", "t1", "--owner", "o",
                        "--scope", "file:x=add"], cwd=repo, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    outside = tmp_path / "elsewhere"; outside.mkdir()
    r = subprocess.run([BIN / "teardown-check.sh", "--repo", repo, "--task-id", "t1", "--no-herdr"],
                       cwd=outside, env=env, capture_output=True, text=True)
    assert r.returncode == 1 and "[claim]    present" in r.stdout, r.stdout + r.stderr


def test_teardown_explicit_ledger_preserved_from_outside(repo, tmp_path):
    led = tmp_path / "explicit.jsonl"
    env = {**os.environ, "SM_CLAIM_LEDGER": str(led), "PYTHONDONTWRITEBYTECODE": "1", "HERDR_ENV": ""}
    r = subprocess.run([sys.executable, BIN / "claim-ledger.py", "claim", "--task-id", "t1", "--owner", "o",
                        "--scope", "file:x=add"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run([BIN / "teardown-check.sh", "--repo", repo, "--task-id", "t1", "--no-herdr"],
                       cwd=tmp_path, env=env, capture_output=True, text=True)
    assert r.returncode == 1 and "[claim]    present" in r.stdout, r.stdout + r.stderr


def test_scope_nested_untracked_enumerated(repo):
    (repo / "pkg" / "nested").mkdir(parents=True); (repo / "pkg" / "nested" / "secret").write_text("x")
    r = drift(repo, "f", "pkg/*")
    assert r.returncode == 1 and "DRIFT:  pkg/nested/secret" in r.stdout, r.stdout
    assert drift(repo, "f", "pkg/**").returncode == 0


def test_scope_status_error_is_unknown(repo):
    (repo / ".git" / "index").write_bytes(b"garbage")
    assert drift(repo, "f").returncode == 3


@pytest.mark.parametrize("pat", ["p[!x]q", "p[^x]q", "p[+--]q", "p[a-z]q", "p[!a-c]q"])
def test_scope_charclass_never_matches_slash(repo, pat):
    (repo / "p").mkdir(); (repo / "p" / "q").write_text("y"); (repo / "pzq").write_text("y")
    r = drift(repo, "f", pat)
    assert "DRIFT:  p/q" in r.stdout and r.returncode == 1


def test_scope_negated_class_slash_no_deeper(repo):
    (repo / "ab").mkdir(); (repo / "a" ).mkdir(); (repo / "a" / "b").write_text("x")
    r = drift(repo, "f", "a[!x]b")
    assert r.returncode == 1 and "DRIFT:  a/b" in r.stdout


@pytest.mark.parametrize("pat", ["[", "a[b", "[]", "[a/b]", "[z-a]"])
def test_scope_malformed_glob_is_usage_no_match(repo, pat):
    r = drift(repo, pat)
    assert r.returncode == 2 and "OK:" not in r.stdout
