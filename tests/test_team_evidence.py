"""Hermetic tests for evidence-based completion/teardown/scope: bin/verify-gate.sh, teardown-check.sh,
scope-drift.py, scope-overlap.py (mock `gh`), claim-ledger.py. Real scripts, real git repos in tmp_path;
fake `herdr`/`gh`/`git` executables only -- no live Herdr, no network."""
import json, os, stat, subprocess, sys
import pytest
from conftest import ROOT, load

BIN = ROOT / "bin"


def git(cwd, *a, check=True):
    r = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True)
    if check and r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


def run(cmd, env=None, **kw):
    e = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, env=e, **kw)


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    git(d, "config", "user.email", "t@t"); git(d, "config", "user.name", "t")
    (d / "f").write_text("a\n"); (d / "keep").write_text("k\n")
    git(d, "add", "-A"); git(d, "commit", "-qm", "c1")
    git(d, "checkout", "-qb", "feat")
    (d / "f").write_text("a\nb\n"); git(d, "commit", "-qam", "c2")
    return d


def head(d):
    return git(d, "rev-parse", "HEAD")


def gate(d, sha=None, *extra, env=None):
    return run([BIN / "verify-gate.sh", "--worktree", d, "--base", "main",
                "--checked-sha", sha if sha is not None else head(d), *extra], env=env)


# ---------------- verify-gate ----------------
def test_gate_selfcheck():
    assert run([BIN / "verify-gate.sh", "--selfcheck"]).returncode == 0


def test_gate_passes_committed_clean_reviewed_sha(repo):
    r = gate(repo)
    assert r.returncode == 0 and "PASS" in r.stdout and "scope-unchecked" in r.stdout


def test_gate_uncommitted_vs_committed(repo):
    reviewed = head(repo)
    (repo / "f").write_text("changed but uncommitted\n")
    r = gate(repo, reviewed)
    assert r.returncode == 1 and "dirty" in r.stdout
    git(repo, "commit", "-qam", "c3")                     # committing moves HEAD -> old reviewed SHA is stale
    r = gate(repo, reviewed)
    assert r.returncode == 1 and "head moved" in r.stdout
    assert gate(repo).returncode == 0                      # the actual committed SHA passes


def test_gate_untracked_file_is_dirty(repo):
    (repo / "new.txt").write_text("x")
    r = gate(repo)
    assert r.returncode == 1 and "dirty" in r.stdout


@pytest.mark.parametrize("bad", ["feat", "HEAD", "abc1234", "", "z" * 40])
def test_gate_rejects_non_full_sha(repo, bad):
    r = run([BIN / "verify-gate.sh", "--worktree", repo, "--base", "main", "--checked-sha", bad])
    assert r.returncode != 0 and "PASS" not in r.stdout
    if bad:
        assert "full lowercase commit SHA" in r.stdout


def test_gate_short_prefix_of_head_refused(repo):
    r = gate(repo, head(repo)[:12])
    assert r.returncode == 1 and "PASS" not in r.stdout


def test_gate_empty_change_refused(repo):
    git(repo, "reset", "-q", "--hard", "main")
    r = gate(repo)
    assert r.returncode == 1 and "no changes vs base" in r.stdout


def test_gate_unresolvable_base_refused(repo):
    r = run([BIN / "verify-gate.sh", "--worktree", repo, "--base", "nope", "--checked-sha", head(repo)])
    assert r.returncode == 1 and "does not resolve" in r.stdout


def test_gate_merge_in_progress_refused(repo):
    git(repo, "checkout", "-q", "main")
    (repo / "f").write_text("main side\n"); git(repo, "commit", "-qam", "m")
    git(repo, "checkout", "-q", "feat")
    assert subprocess.run(["git", "-C", str(repo), "merge", "main"], capture_output=True).returncode != 0
    r = gate(repo)
    assert r.returncode == 1 and "git operation in progress: MERGE_HEAD" in r.stdout
    assert "dirty" in r.stdout                              # unmerged index entries also show as dirty


def test_gate_in_progress_even_with_clean_status(repo):
    # MERGE_HEAD present while the tree/index look clean (e.g. `merge --no-commit` of an already-equal tree)
    (repo / ".git" / "MERGE_HEAD").write_text(head(repo) + "\n")
    r = gate(repo)
    assert r.returncode == 1 and "MERGE_HEAD" in r.stdout


def test_gate_rebase_state_refused(repo):
    (repo / ".git" / "rebase-merge").mkdir()
    r = gate(repo)
    assert r.returncode == 1 and "rebase-merge" in r.stdout


def test_gate_corrupt_index_refuses_not_clean(repo):
    (repo / ".git" / "index").write_bytes(b"garbage-not-an-index")
    r = gate(repo, head(repo))
    assert r.returncode == 1 and "PASS" not in r.stdout
    assert "cannot read working-tree status" in r.stdout


def test_gate_git_failure_on_diff_refuses(repo, tmp_path):
    # a git that fails only for `diff` must not look like "non-empty change"
    real = subprocess.check_output(["which", "git"], text=True).strip()
    fb = tmp_path / "fb"; fb.mkdir()
    sh = fb / "git"
    sh.write_text(f'#!/usr/bin/env bash\ncase " $* " in *" diff --quiet "*) echo boom >&2; exit 128;; esac\nexec {real} "$@"\n')
    sh.chmod(0o755)
    r = gate(repo, env={"PATH": f"{fb}:{os.environ['PATH']}"})
    assert r.returncode == 1 and "cannot diff vs base" in r.stdout and "PASS" not in r.stdout


def test_gate_test_command_dirtying_tree_refused(repo):
    r = gate(repo, None, "--test", "echo x > artifact.txt")
    assert r.returncode == 1 and "left the worktree dirty" in r.stdout


# ---- gate scope wiring ----
def test_gate_scope_declared_ok_and_unexpected_refuses(repo):
    assert "scope-ok" in gate(repo, None, "--allow", "f").stdout
    r = gate(repo, None, "--allow", "other.txt")
    assert r.returncode == 1 and "scope drift: f" in r.stdout


def test_gate_scope_env_used_only_without_flag(repo):
    env = {"SM_ALLOWED_PATHS": "other.txt\nkeep"}
    r = gate(repo, env=env)
    assert r.returncode == 1 and "scope drift" in r.stdout
    assert gate(repo, None, "--allow", "f", env=env).returncode == 0   # flag wins over env


def test_gate_scope_deleted_file_is_drift(repo):
    git(repo, "rm", "-q", "keep"); git(repo, "commit", "-qm", "rm")
    r = gate(repo, None, "--allow", "f")
    assert r.returncode == 1 and "keep" in r.stdout
    assert gate(repo, None, "--allow", "f", "--allow", "keep").returncode == 0


# ---------------- scope-drift ----------------
def drift(d, *allow, base="main", extra=()):
    a = [x for p in allow for x in ("--allow", p)]
    return run([sys.executable, BIN / "scope-drift.py", "--worktree", d, "--base", base, *a, *extra])


def test_scope_drift_selfcheck():
    assert run([sys.executable, BIN / "scope-drift.py", "selfcheck"]).returncode == 0


def test_scope_drift_declared_vs_unexpected(repo):
    assert drift(repo, "f").returncode == 0
    r = drift(repo, "keep")
    assert r.returncode == 1 and "DRIFT:  f" in r.stdout


def test_scope_drift_sees_untracked_and_uncommitted_delete(repo):
    (repo / "new.txt").write_text("u"); (repo / "keep").unlink()
    r = drift(repo, "f")
    assert r.returncode == 1
    assert "DRIFT:  new.txt" in r.stdout and "worktree:??" in r.stdout
    assert "DRIFT:  keep" in r.stdout and "worktree: D" in r.stdout


def test_scope_drift_substring_and_rename(repo):
    (repo / "f.orig").write_text("o"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "o")
    assert drift(repo, "f").returncode == 1                  # 'f' must not allow 'f.orig'
    git(repo, "mv", "keep", "moved"); git(repo, "commit", "-qm", "mv")
    r = drift(repo, "f", "f.orig", "moved")
    assert r.returncode == 1 and "DRIFT:  keep" in r.stdout  # rename's OLD path is checked too


def test_scope_drift_glob_star_does_not_cross_slash(repo):
    (repo / "d" / "s").mkdir(parents=True); (repo / "d" / "s" / "x").write_text("x")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "d")
    assert drift(repo, "f", "d/*").returncode == 1
    assert drift(repo, "f", "d/**").returncode == 0
    assert drift(repo, "f", "d/").returncode == 0


def test_scope_drift_git_failure_is_unknown_not_ok(repo):
    r = drift(repo, "f", base="no-such-ref")
    assert r.returncode == 3 and "unknown" in r.stdout.lower() and "SCOPE-RESULT: ok" not in r.stdout
    r = drift(repo.parent / "not-a-repo", "f")
    assert r.returncode == 3


def test_scope_drift_bad_pattern_usage(repo):
    assert drift(repo, "/abs").returncode != 0
    assert run([sys.executable, BIN / "scope-drift.py", "--worktree", repo, "--base", "main"],
               env={"SM_ALLOWED_PATHS": ""}).returncode == 2


# ---------------- teardown-check ----------------
def fake(dirpath, name, body):
    dirpath.mkdir(parents=True, exist_ok=True)
    p = dirpath / name
    p.write_text("#!/usr/bin/env bash\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return dirpath


HERDR_ABSENT = 'echo \'{"error":{"code":"agent_not_found"}}\' >&2; exit 1\n'


def td(d, tid, *extra, env=None, tmp=None):
    e = {"SM_CLAIM_LEDGER": str(d.parent / "claims.jsonl"), "HERDR_ENV": ""}
    e.update(env or {})
    return run([BIN / "teardown-check.sh", "--task-id", tid, "--repo", d, *extra], env=e)


def test_teardown_selfcheck():
    r = run([BIN / "teardown-check.sh", "--selfcheck"])
    assert r.returncode == 0, r.stdout + r.stderr


def test_teardown_unknown_is_not_success(repo):
    r = td(repo, "t1")                                       # herdr unverifiable
    assert r.returncode == 3 and "UNVERIFIED" in r.stdout and "[herdr]    unknown" in r.stdout
    assert "TEARDOWN: clean" not in r.stdout


def test_teardown_no_herdr_declared_is_explicit_clean(repo):
    r = td(repo, "t1", "--no-herdr")
    assert r.returncode == 0 and "skipped" in r.stdout and "TEARDOWN: clean" in r.stdout


def test_teardown_present_beats_unknown(repo):
    git(repo, "branch", "sm/t2")
    r = td(repo, "t2")
    assert r.returncode == 1 and "[branch]   present" in r.stdout


def test_teardown_branch_substring_id_not_confused(repo):
    git(repo, "branch", "sm/foo-bar")
    r = td(repo, "foo", "--no-herdr")
    assert r.returncode == 0 and "[branch]   clean" in r.stdout


def test_teardown_worktree_substring_id_not_confused(repo, tmp_path):
    git(repo, "worktree", "add", "-q", "-b", "sm/foo-bar", str(tmp_path / "wt"), "main")
    assert "[worktree] clean" in td(repo, "foo", "--no-herdr").stdout
    assert "[worktree] present" in td(repo, "foo-bar", "--no-herdr").stdout


def test_teardown_branch_git_failure_is_unknown(repo, tmp_path):
    real = subprocess.check_output(["which", "git"], text=True).strip()
    fb = fake(tmp_path / "fb", "git", f'case "$*" in *"refs/heads/sm/"*) echo bad >&2; exit 128;; esac\nexec {real} "$@"\n')
    r = td(repo, "t3", "--no-herdr", env={"PATH": f"{fb}:{os.environ['PATH']}"})
    assert "[branch]   unknown" in r.stdout and r.returncode == 3 and "[branch]   clean" not in r.stdout


def test_teardown_claim_match_is_anchored_to_status_line(repo, tmp_path):
    led = tmp_path / "claims.jsonl"
    env = {"SM_CLAIM_LEDGER": str(led)}
    cl = [sys.executable, BIN / "claim-ledger.py"]
    assert run([*cl, "claim", "--task-id", "other", "--owner", "see [victim] here"], env=env).returncode == 0
    r = td(repo, "victim", "--no-herdr", env=env)
    assert r.returncode == 0 and "[claim]    clean" in r.stdout          # id only inside another claim's owner text
    assert run([*cl, "claim", "--task-id", "victim", "--owner", "me"], env=env).returncode == 0
    r = td(repo, "victim", "--no-herdr", env=env)
    assert r.returncode == 1 and "[claim]    present" in r.stdout


def test_teardown_malformed_claim_ledger_is_unknown(repo, tmp_path):
    led = tmp_path / "claims.jsonl"; led.write_text("{not json\n")
    r = td(repo, "t4", "--no-herdr", env={"SM_CLAIM_LEDGER": str(led)})
    assert "[claim]    unknown" in r.stdout and r.returncode == 3


def herdr_env(tmp_path, body):
    fb = fake(tmp_path / "hb", "herdr", body)
    return {"PATH": f"{fb}:{os.environ['PATH']}", "HERDR_ENV": "1"}


def test_teardown_herdr_exact_names_present_absent_unknown(repo, tmp_path):
    present = herdr_env(tmp_path, f'[ "$3" = sm-t5 ] && {{ echo ok; exit 0; }}\n{HERDR_ABSENT}')
    r = td(repo, "t5", env=present)
    assert r.returncode == 1 and "[herdr]    present" in r.stdout
    r = td(repo, "t5-extra", env=present)                      # sm-t5 is NOT sm-t5-extra: exact names only
    assert r.returncode == 0 and "[herdr]    clean" in r.stdout
    broken = herdr_env(tmp_path / "b", 'echo \'{"error":{"code":"daemon_unavailable"}}\' >&2; exit 2\n')
    r = td(repo, "t5", env=broken)
    assert r.returncode == 3 and "[herdr]    unknown" in r.stdout and "[herdr]    clean" not in r.stdout


def test_teardown_extra_agent_exact_name(repo, tmp_path):
    env = herdr_env(tmp_path, f'[ "$3" = sm-chk-t6 ] && {{ echo ok; exit 0; }}\n{HERDR_ABSENT}')
    assert "[herdr]    clean" in td(repo, "t6", env=env).stdout
    r = td(repo, "t6", "--agent", "sm-chk-t6", env=env)
    assert r.returncode == 1 and "[herdr]    present" in r.stdout
    r = td(repo, "t6", "--agent", "sm-chk", env=env)           # prefix of the real name -> not present
    assert r.returncode == 0
    assert td(repo, "t6", "--agent", "bad name").returncode == 2


def test_teardown_herdr_never_mutates(repo, tmp_path):
    log = tmp_path / "calls.log"
    env = herdr_env(tmp_path, f'echo "$@" >> {log}\n{HERDR_ABSENT}')
    td(repo, "t7", "--agent", "x", env=env)
    calls = log.read_text().splitlines()
    assert calls and all(c.startswith("agent get ") for c in calls)


# ---------------- scope-overlap (mock gh) ----------------
def gh_env(tmp_path, body):
    fb = fake(tmp_path / "ghb", "gh", body)
    return {"PATH": f"{fb}:{os.environ['PATH']}"}


def overlap(env, *scopes, extra=()):
    s = [x for sc in scopes for x in ("--scope", sc)]
    return run([sys.executable, BIN / "scope-overlap.py", "--repo", "o/r", *s, *extra], env=env)


def prs_json(tmp_path, prs):
    f = tmp_path / "prs.json"; f.write_text(json.dumps(prs))
    return gh_env(tmp_path, f'cat {f}\n')


PRS = [
    {"number": 1, "url": "u1", "title": "a", "body": "x\nSecondmate-Scope: symbol:Pay=replace\n"},
    {"number": 2, "url": "u2", "title": "b", "body": "Secondmate-Scope: symbol:Pay=add"},
    {"number": 3, "url": "u3", "title": "c", "body": "no declaration here"},
    {"number": 4, "url": "u4", "title": "d", "body": "Secondmate-Scope: garbage"},
    {"number": 5, "url": "u5", "title": "e", "body": "Secondmate-Scope: symbol:Payment=remove"},
]


def test_overlap_conflict_undeclared_invalid_reported(tmp_path):
    r = overlap(prs_json(tmp_path, PRS), "symbol:Pay=add")
    assert r.returncode == 1
    assert "CONFLICT: PR #1" in r.stdout and "PR #2 " not in r.stdout.split("UNDECLARED")[0]
    assert "PR #5" not in r.stdout.split("SCOPE-OVERLAP")[0].replace("UNDECLARED", "")  # fuzzy name: no hit
    assert "UNDECLARED: PR #3" in r.stdout and "INVALID: PR #4" in r.stdout


def test_overlap_none_still_lists_undeclared(tmp_path):
    r = overlap(prs_json(tmp_path, PRS), "symbol:Pay=replace", extra=["--exclude-pr", "1", "--exclude-pr", "2"])
    assert r.returncode == 0 and "SCOPE-OVERLAP: none" in r.stdout and "UNDECLARED: PR #3" in r.stdout


@pytest.mark.parametrize("body", [
    'echo "HTTP 403: Resource not accessible" >&2; exit 1\n',
    'echo "dial tcp: lookup api.github.com: no such host" >&2; exit 1\n',
    'echo "not json"\n',
    'echo \'{"a":1}\'\n',
])
def test_overlap_gh_errors_are_unknown_never_none(tmp_path, body):
    r = overlap(gh_env(tmp_path, body), "symbol:Pay=add")
    assert r.returncode == 3 and "SCOPE-OVERLAP: unknown" in r.stdout and "SCOPE-OVERLAP: none" not in r.stdout


def test_overlap_gh_missing_is_unknown(tmp_path):
    r = overlap({"PATH": "/nonexistent"}, "symbol:Pay=add")
    assert r.returncode == 3 and "SCOPE-OVERLAP: unknown" in r.stdout


def test_overlap_truncated_list_is_unknown(tmp_path):
    r = overlap(prs_json(tmp_path, PRS), "symbol:Pay=add", extra=["--limit", "5"])
    assert r.returncode == 3 and "truncated" in r.stdout


def test_overlap_usage_errors(tmp_path):
    assert overlap({}, "bad").returncode == 2
    assert overlap({}).returncode == 2


def test_overlap_grammar_matches_claim_ledger():
    mod = load("scope-overlap")
    assert mod.ADDITIVE == {"add", "extend", "modify"} and mod.DESTRUCTIVE == {"replace", "remove", "rename", "migrate"}
    assert mod.parse_scope("symbol:X=frobnicate") is None


def test_claim_ledger_is_local_only_documented():
    assert "does NOT" in (BIN / "claim-ledger.py").read_text().split('"""')[1] and "scope-overlap" in (BIN / "claim-ledger.py").read_text()
