"""bin/merge-sequencer.sh PR mode (--via-pr) builds its merge on origin/<base>.

Each test runs the REAL script against a local bare "origin" through a FAKE `gh`
(copied verbatim from the script's own FAKEGH heredoc) whose `pr merge` really
advances origin/main. No network. Local ledger-only commits must be carried;
non-ledger local commits and conflicting ledgers are refused.
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parent.parent
MS = ROOT / "bin" / "merge-sequencer.sh"
HOLD = ROOT / "bin" / "hold.py"
IDENT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(*args, cwd=None, git_dir=None, check=True):
    cmd = ["git"]
    if git_dir is not None:
        cmd += ["--git-dir", str(git_dir)]
    if cwd is not None:
        cmd += ["-C", str(cwd)]
    cmd += [str(a) for a in args]
    r = subprocess.run(cmd, capture_output=True, text=True, env=dict(os.environ, **IDENT))
    if check and r.returncode != 0:
        raise AssertionError(f"git {' '.join(cmd)} rc={r.returncode}: {r.stderr.strip()}")
    return r


def install_fake_gh(fakebin):
    """Copy the fake gh (the FAKEGH heredoc) verbatim out of bin/merge-sequencer.sh."""
    lines = (ROOT / "bin" / "merge-sequencer.sh").read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if "<<'FAKEGH_EOF'" in ln) + 1
    body = []
    for ln in lines[start:]:
        if ln == "FAKEGH_EOF":
            break
        body.append(ln)
    assert body and body[0].startswith("#!"), "FAKEGH heredoc not found"
    fakegh = fakebin / "fakegh"
    fakegh.write_text("\n".join(body) + "\n")
    fakegh.chmod(0o755)
    shutil.copyfile(fakegh, fakebin / "gh")   # the name `gh` is what PATH lookup needs
    (fakebin / "gh").chmod(0o755)


def setup(tmp_path):
    t = pathlib.Path(tmp_path)
    origin = t / "origin.git"
    git("init", "-q", "--bare", origin, cwd=t)
    seed = t / "seed"
    git("init", "-q", "-b", "main", seed, cwd=t)
    (seed / "audit").mkdir()
    (seed / "audit" / "INDEX.md").write_text("index\n")
    (seed / "decisions.jsonl").write_text("h1\n")
    (seed / "base.txt").write_text("base\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "seed", cwd=seed)
    git("push", "-q", origin, "main", cwd=seed)   # BEFORE the hook: the only direct push to main
    git("symbolic-ref", "HEAD", "refs/heads/main", git_dir=origin)   # clones must check out main
    hook = origin / "hooks" / "pre-receive"       # from now on main moves only via the PR merge
    hook.write_text('#!/bin/sh\n'
                    'while read o n r; do [ "$r" = refs/heads/main ] && '
                    '{ echo "main is only moved by PR merge" >&2; exit 1; }; done\n'
                    'exit 0\n')
    hook.chmod(0o755)
    primary = t / "primary"
    git("clone", "-q", origin, primary, cwd=t)
    git("config", "user.name", "t", cwd=primary)   # the script's own merges need an identity
    git("config", "user.email", "t@t", cwd=primary)
    git("config", f"url.{origin}.insteadOf", "https://github.com/test/repo.git", cwd=primary)
    git("remote", "set-url", "origin", "https://github.com/test/repo.git", cwd=primary)
    wt = t / "wt"
    git("worktree", "add", "-q", "-b", "sm/task", wt, "main", cwd=primary)
    (wt / "task.py").write_text("feature\n")
    git("add", "-A", cwd=wt)
    git("commit", "-q", "-m", "task", cwd=wt)
    checked = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
    holds = t / "holds.jsonl"
    henv = dict(os.environ, SM_HOLD_LEDGER=str(holds))
    out = subprocess.run([sys.executable, "-B", str(HOLD), "hold", "--task", "task",
                          "--q", "merge?", "--sha", checked],
                         capture_output=True, text=True, env=henv, check=True).stdout.splitlines()
    hold_id, token = out[0], out[1].split("token: ", 1)[1]
    subprocess.run([sys.executable, "-B", str(HOLD), "answer", hold_id, "--token", token,
                    "--a", "yes", "--sha", checked],
                   capture_output=True, text=True, env=henv, check=True)
    fakebin = t / "fakebin"
    fakebin.mkdir()
    install_fake_gh(fakebin)
    (t / "fakegh-state").mkdir()
    (t / "tmp").mkdir()
    env = dict(os.environ)
    env["PATH"] = str(fakebin) + os.pathsep + env.get("PATH", "")
    env["FAKE_GH_DIR"] = str(t / "fakegh-state")
    env["FAKE_GH_ORIGIN"] = str(origin)
    env["SM_HOLD_LEDGER"] = str(holds)
    env["SM_LOOP_STATE"] = str(t / "state")
    env["SM_MERGE_LEDGER"] = str(t / "merge-ledger.jsonl")   # outside the repo
    env["SM_PR_POLL_INTERVAL"] = "0"
    env.pop("SM_HOLD_DELTA_EQUIVALENCE", None)
    env["TMPDIR"] = str(t / "tmp")
    return SimpleNamespace(t=t, origin=origin, primary=primary, wt=wt, checked=checked,
                           hold_id=hold_id, env=env, ledger=t / "merge-ledger.jsonl")


def run_ms(s):
    return subprocess.run(
        ["bash", str(MS), "--repo", str(s.primary), "--worktree", str(s.wt),
         "--branch", "sm/task", "--base", "main", "--checked-sha", s.checked,
         "--via-pr", "--hold-id", s.hold_id, "--wait-timeout", "30", "--pr-timeout", "20"],
        capture_output=True, text=True, env=s.env)


def origin_main(s):
    return git("rev-parse", "main", git_dir=s.origin).stdout.strip()


def primary_main(s):
    return git("rev-parse", "main", cwd=s.primary).stdout.strip()


def origin_files(s):
    return git("ls-tree", "-r", "--name-only", "main", git_dir=s.origin).stdout.split()


def is_ancestor(old, new, **kw):
    return git("merge-base", "--is-ancestor", old, new, check=False, **kw).returncode == 0


def no_pr_branch_on_origin(s, scen):
    refs = git("show-ref", git_dir=s.origin, check=False).stdout
    assert "refs/heads/sm-pr/task" not in refs, f"{scen}: sm-pr/task was pushed to origin"


def ledger_records(s):
    if not s.ledger.exists():
        return []
    return [json.loads(x) for x in s.ledger.read_text().splitlines() if x.strip()]


def clone_origin(s):
    clone = s.t / "clone"
    git("clone", "-q", s.origin, clone, cwd=s.t)
    return clone


def advance_origin_main(s, clone):
    """Move origin/main to the clone's main: the hook forbids a direct push, so the
    objects go up on a side branch and the ref itself is advanced with update-ref
    (the same ref-update the fake gh's `pr merge` performs)."""
    sha = git("rev-parse", "HEAD", cwd=clone).stdout.strip()
    git("push", "-q", "origin", "main:refs/heads/_advance", cwd=clone)
    git("update-ref", "refs/heads/main", sha, git_dir=s.origin)
    git("update-ref", "-d", "refs/heads/_advance", git_dir=s.origin)
    return sha


def test_local_behind_fast_forwards_then_merges(tmp_path):
    s = setup(tmp_path)
    clone = clone_origin(s)
    (clone / "other.txt").write_text("other\n")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "other work", cwd=clone)
    advance_origin_main(s, clone)
    r = run_ms(s)
    assert r.returncode == 0, f"(a) local-behind expected rc 0, got {r.returncode}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    assert "merged" in (r.stdout + r.stderr).lower(), "(a) expected a 'merged' report"
    files = origin_files(s)
    assert "task.py" in files and "other.txt" in files, f"(a) origin main must hold task.py and other.txt, has {files}"
    assert primary_main(s) == origin_main(s), "(a) primary main must be fast-forwarded to origin main"
    assert any(x.get("branch") == "sm/task" and x.get("reason_code") == "SUCCESS"
               for x in ledger_records(s)), "(a) the SUCCESS record is missing from the merge ledger"


def test_local_ahead_with_ledger_only_commit_merges(tmp_path):
    s = setup(tmp_path)
    with open(s.primary / "decisions.jsonl", "a") as f:
        f.write("h2\n")
    git("add", "-A", cwd=s.primary)
    git("commit", "-q", "-m", "audit: ledgers right before old merge", cwd=s.primary)
    old = primary_main(s)
    r = run_ms(s)
    assert r.returncode == 0, f"(b) local-ahead expected rc 0, got {r.returncode}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    assert is_ancestor(old, "main", git_dir=s.origin), "(b) the ledger-only commit must be carried into origin main"
    assert is_ancestor(old, "main", cwd=s.primary), "(b) primary main's history must not be rewritten"


def test_local_ahead_with_non_ledger_commit_is_refused(tmp_path):
    s = setup(tmp_path)
    before = origin_main(s)
    (s.primary / "stray.txt").write_text("stray\n")
    git("add", "-A", cwd=s.primary)
    git("commit", "-q", "-m", "stray work", cwd=s.primary)
    r = run_ms(s)
    assert r.returncode == 2, f"(c) stray commit expected rc 2, got {r.returncode}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    assert "not ledger-only audit commits" in r.stderr, "(c) expected the ledger-only refusal message"
    assert origin_main(s) == before, "(c) origin main must be untouched"
    no_pr_branch_on_origin(s, "(c)")


def test_diverged_with_conflicting_ledger_is_refused(tmp_path):
    s = setup(tmp_path)
    (s.primary / "audit" / "INDEX.md").write_text("local index\n")
    git("add", "-A", cwd=s.primary)
    git("commit", "-q", "-m", "audit: ledgers right before x", cwd=s.primary)
    clone = clone_origin(s)
    (clone / "audit" / "INDEX.md").write_text("origin index\n")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "origin index", cwd=clone)
    pushed = advance_origin_main(s, clone)
    r = run_ms(s)
    assert r.returncode == 3, f"(d) conflicting ledger expected rc 3, got {r.returncode}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    assert "DIVERGED" in r.stderr, "(d) expected the DIVERGED report"
    assert origin_main(s) == pushed, "(d) origin main must still be exactly the clone's pushed commit"
    no_pr_branch_on_origin(s, "(d)")
    assert any(x.get("reason_code") == "MERGE_CONFLICT" for x in ledger_records(s)), \
        "(d) the MERGE_CONFLICT record is missing from the merge ledger"


def test_diverged_with_pure_append_ledgers_carries_both(tmp_path):
    s = setup(tmp_path)
    with open(s.primary / "decisions.jsonl", "a") as f:
        f.write("local-line\n")
    git("add", "-A", cwd=s.primary)
    git("commit", "-q", "-m", "audit: ledgers right before y", cwd=s.primary)
    clone = clone_origin(s)
    with open(clone / "decisions.jsonl", "a") as f:
        f.write("origin-line\n")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "origin ledger line", cwd=clone)
    advance_origin_main(s, clone)
    local_main = primary_main(s)
    r = run_ms(s)
    assert r.returncode == 0, f"(e) pure-append ledgers expected rc 0, got {r.returncode}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    dec = git("show", "main:decisions.jsonl", git_dir=s.origin).stdout
    assert "local-line" in dec and "origin-line" in dec, "(e) both appended ledger lines must be carried"
    assert "task.py" in origin_files(s), "(e) task.py must reach origin main"
    assert is_ancestor(local_main, "main", git_dir=s.origin), "(e) primary main must be an ancestor of origin main"
