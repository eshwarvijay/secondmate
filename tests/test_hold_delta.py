"""Delta-equivalence (SM_HOLD_DELTA_EQUIVALENCE) tests for bin/hold.py check-merge.

Drives the REAL CLI via subprocess (no repo imports): each test builds a throwaway git repo,
opens+answers a hold bound to the task commit, then checks whether check-merge authorizes a
later tip under the delta-equivalence rule (flag on) or refuses (flag off / rule violated).
"""
import json
import os
import pathlib
import subprocess
import sys

HOLD = str(pathlib.Path(__file__).resolve().parents[1] / "bin" / "hold.py")


def make_env(tmp_path, delta):
    env = dict(os.environ)
    env["SM_HOLD_LEDGER"] = str(tmp_path / "decisions.jsonl")
    if delta:
        env["SM_HOLD_DELTA_EQUIVALENCE"] = "1"
    else:
        env.pop("SM_HOLD_DELTA_EQUIVALENCE", None)   # flag must be absent, not merely falsy
    return env


def run_hold(args, env, cwd):
    return subprocess.run([sys.executable, HOLD, *args], cwd=str(cwd), env=env,
                           capture_output=True, text=True)


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    assert p.returncode == 0, f"git {' '.join(args)} failed: {p.stderr}"
    return p.stdout.strip()


def make_repo(tmp_path):
    """Base on main; sm/t adds task.py (sha returned); main then adds other.txt; ends on sm/t."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main", ".")
    (repo / "base.txt").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    git(repo, "checkout", "-q", "-b", "sm/t")
    (repo / "task.py").write_text("feature\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "task")
    held = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    (repo / "other.txt").write_text("main moves\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "main moves")
    git(repo, "checkout", "-q", "sm/t")
    return repo, held


def hold_and_answer(env, repo, held):
    p = run_hold(["hold", "--task", "t", "--q", "merge?", "--sha", held], env, repo)
    assert p.returncode == 0, f"hold failed: {p.stderr}"
    lines = p.stdout.splitlines()
    hid, tok = lines[0], lines[1][len("token: "):]
    a = run_hold(["answer", hid, "--token", tok, "--a", "yes", "--sha", held], env, repo)
    assert a.returncode == 0, f"answer failed: {a.stderr}"
    return hid


def check(env, repo, hid, tip):
    return run_hold(["check-merge", "--id", hid, "--sha", tip, "--task", "t",
                     "--repo", str(repo), "--base", "main", "--branch", "sm/t"], env, repo)


def ledger_events(env):
    path = pathlib.Path(env["SM_HOLD_LEDGER"])
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def reused_events(env):
    return [e for e in ledger_events(env) if e.get("ev") == "hold_reused"]


def test_pure_main_merge_is_accepted_with_flag(tmp_path):
    repo, held = make_repo(tmp_path)
    env = make_env(tmp_path, delta=True)
    hid = hold_and_answer(env, repo, held)
    git(repo, "merge", "--no-edit", "main")
    tip = git(repo, "rev-parse", "HEAD")
    p = check(env, repo, hid, tip)
    assert p.returncode == 0, f"pure base merge must be authorized: {p.stderr}"
    assert "reused" in p.stderr, f"stderr should carry the reuse note: {p.stderr}"
    evs = reused_events(env)
    assert len(evs) == 1, f"expected exactly one hold_reused line, got {len(evs)}: {p.stderr}"
    assert evs[0]["from_sha"] == held, f"wrong from_sha: {evs[0]}"
    assert evs[0]["to_sha"] == tip, f"wrong to_sha: {evs[0]}"
    assert evs[0]["id"] == hid, f"wrong hold id: {evs[0]}"


def test_ledger_only_commit_is_accepted_with_flag(tmp_path):
    repo, held = make_repo(tmp_path)
    env = make_env(tmp_path, delta=True)
    hid = hold_and_answer(env, repo, held)
    (repo / "audit").mkdir()
    (repo / "audit" / "note.md").write_text("audit note\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "ledger only")
    tip = git(repo, "rev-parse", "HEAD")
    p = check(env, repo, hid, tip)
    assert p.returncode == 0, f"ledger-only tip must be authorized: {p.stderr}"
    assert len(reused_events(env)) == 1, f"expected one hold_reused line: {p.stderr}"


def test_task_file_changed_after_merge_is_refused(tmp_path):
    repo, held = make_repo(tmp_path)
    env = make_env(tmp_path, delta=True)
    hid = hold_and_answer(env, repo, held)
    git(repo, "merge", "--no-edit", "main")
    (repo / "task.py").write_text("feature changed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "edit task after merge")
    tip = git(repo, "rev-parse", "HEAD")
    p = check(env, repo, hid, tip)
    assert p.returncode != 0, "a task-file edit after the merge must be refused"
    assert "task file task.py changed" in p.stderr, f"stderr should name the task file: {p.stderr}"


def test_rebased_tip_is_refused(tmp_path):
    repo, held = make_repo(tmp_path)
    env = make_env(tmp_path, delta=True)
    hid = hold_and_answer(env, repo, held)
    git(repo, "rebase", "main")
    tip = git(repo, "rev-parse", "HEAD")
    p = check(env, repo, hid, tip)
    assert p.returncode != 0, "a rebased tip must be refused (held sha no longer an ancestor)"
    assert "not an ancestor" in p.stderr, f"stderr should say the held sha is not an ancestor: {p.stderr}"


def test_flag_off_refuses_the_same_merge(tmp_path):
    repo, held = make_repo(tmp_path)
    env = make_env(tmp_path, delta=False)
    hid = hold_and_answer(env, repo, held)
    git(repo, "merge", "--no-edit", "main")
    tip = git(repo, "rev-parse", "HEAD")
    p = check(env, repo, hid, tip)
    assert p.returncode != 0, "with the flag off the same merge must still be refused"
    assert "not bound to sha" in p.stderr, f"stderr should report the sha binding: {p.stderr}"
    assert not reused_events(env), f"no hold_reused line may be written on refusal: {p.stderr}"


def test_unanswered_hold_is_refused_even_with_flag(tmp_path):
    repo, held = make_repo(tmp_path)
    env = make_env(tmp_path, delta=True)
    p = run_hold(["hold", "--task", "t", "--q", "merge?", "--sha", held], env, repo)
    assert p.returncode == 0, f"hold failed: {p.stderr}"
    hid = p.stdout.splitlines()[0]
    git(repo, "merge", "--no-edit", "main")
    tip = git(repo, "rev-parse", "HEAD")
    p = check(env, repo, hid, tip)
    assert p.returncode != 0, "an unanswered hold must be refused even with the flag on"
    assert "not answered" in p.stderr, f"stderr should say the hold is unanswered: {p.stderr}"


def test_team_mode_keeps_exact_sha_even_with_legacy_delta_flag(tmp_path):
    repo, held = make_repo(tmp_path)
    env = make_env(tmp_path, delta=True)
    hid = hold_and_answer(env, repo, held)
    env.update(SM_TEAM_MODE="1", SM_TEAM_EVENTS_DIR=str(tmp_path / "events"))
    assert check(env, repo, hid, held).returncode == 0
    before = pathlib.Path(env["SM_HOLD_LEDGER"]).read_bytes()
    git(repo, "merge", "--no-edit", "main")
    for audit_change in (False, True):
        if audit_change:
            (repo / "audit").mkdir()
            (repo / "audit" / "note.md").write_text("new unauthorised audit content\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "audit: changed after approval")
        tip = git(repo, "rev-parse", "HEAD")
        result = check(env, repo, hid, tip)
        assert result.returncode != 0, result.stderr
        assert "not bound to sha" in result.stderr
        assert pathlib.Path(env["SM_HOLD_LEDGER"]).read_bytes() == before
        assert not (tmp_path / "events").exists()


def test_check_merge_is_read_only_when_refusing(tmp_path):
    repo, held = make_repo(tmp_path)
    env = make_env(tmp_path, delta=True)
    hid = hold_and_answer(env, repo, held)
    git(repo, "merge", "--no-edit", "main")
    (repo / "task.py").write_text("feature changed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "edit task after merge")
    tip = git(repo, "rev-parse", "HEAD")
    before = len(ledger_events(env))
    p = check(env, repo, hid, tip)
    assert p.returncode != 0, "the refusal scenario must refuse"
    assert not reused_events(env), f"a refused check-merge must not write a hold_reused line: {p.stderr}"
    assert len(ledger_events(env)) == before, "a refused check-merge must not append anything to the ledger"
