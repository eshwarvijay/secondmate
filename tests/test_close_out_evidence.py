"""CLI tests for close-out.sh TEAM mode (SM_TEAM_MODE=1): real temp git clones, mock git/herdr failures."""
import json, os, pathlib, re, subprocess, sys, textwrap
import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "close-out.sh"
LEDGER_CLI = ROOT / "bin" / "claim-ledger.py"
REAL_GIT = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()


def sh(*argv, cwd=None, env=None, check=True):
    p = subprocess.run(list(map(str, argv)), cwd=cwd, env=env, capture_output=True, text=True)
    if check and p.returncode:
        raise AssertionError(f"{argv}: {p.stdout}{p.stderr}")
    return p


class Env:
    def __init__(self, tmp, name="t1"):
        self.tmp, self.name = tmp, name
        self.bin = tmp / "mockbin"; self.bin.mkdir()
        self.herdr_log = tmp / "herdr.log"
        self.env = dict(os.environ, SM_CLAIM_LEDGER=str(tmp / "claims.jsonl"), SM_TEAM_MODE="1",
                        PATH=f"{self.bin}:{os.environ['PATH']}", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t", MOCK_HERDR_LOG=str(self.herdr_log))
        for k in ("MOCK_GIT_FAIL", "SM_TEAM_BACKEND"):
            self.env.pop(k, None)
        # git wrapper: MOCK_GIT_FAIL=<subcommand> makes that subcommand exit 128
        w = self.bin / "git"
        w.write_text(textwrap.dedent(f"""\
            #!/bin/bash
            args=("$@"); i=0
            while [ "${{args[$i]}}" = "-C" ] || [ "${{args[$i]}}" = "-c" ]; do i=$((i+2)); done
            if [ -n "${{MOCK_GIT_FAIL:-}}" ] && [ "${{args[$i]}}" = "$MOCK_GIT_FAIL" ]; then echo "mock git failure" >&2; exit 128; fi
            exec {REAL_GIT} "$@"
            """)); w.chmod(0o755)
        self.origin = tmp / "origin.git"
        sh("git", "init", "-q", "--bare", "-b", "main", self.origin, env=self.env)
        self.repo = tmp / "repo"
        sh("git", "clone", "-q", self.origin, self.repo, env=self.env)
        self.git("checkout", "-q", "-b", "main")
        (self.repo / "f").write_text("1"); self.git("add", "f"); self.git("commit", "-qm", "one")
        self.git("push", "-q", "origin", "main")
        self.branch = f"sm/{name}"
        self.wt = tmp / f"wt-{name}"

    def git(self, *a, cwd=None, check=True):
        return sh("git", *a, cwd=cwd or self.repo, env=self.env, check=check)

    def make_task(self, merged=True, wt=None, claim=True):
        self.git("checkout", "-q", "-b", self.branch)
        (self.repo / f"{self.name}.txt").write_text("x"); self.git("add", "."); self.git("commit", "-qm", "task")
        self.git("checkout", "-q", "main")
        if merged:
            self.git("merge", "-q", "--ff-only", self.branch); self.git("push", "-q", "origin", "main")
        self.wt = wt or self.wt
        self.git("worktree", "add", "-q", self.wt, self.branch)
        self.token = None
        if claim:
            out = sh(sys.executable, LEDGER_CLI, "claim", "--task-id", self.name, "--owner", "o", cwd=self.repo, env=self.env).stdout
            self.token = re.search(r"token=(\w+)", out).group(1)

    def herdr(self, body):
        h = self.bin / "herdr"
        h.write_text("#!/bin/bash\necho \"$@\" >> \"$MOCK_HERDR_LOG\"\n" + body + "\n"); h.chmod(0o755)

    def close(self, backend="git", token=None, extra=(), **env):
        args = [SCRIPT, "--repo", self.repo, "--task-id", self.name, "--owner", "o", "--token", token or self.token or "x",
                "--base", "origin/main", *extra]
        if backend:
            args += ["--backend", backend]
        return sh("bash", *args, env={**self.env, **env}, check=False)

    def branch_exists(self):
        return self.git("show-ref", "--verify", "--quiet", f"refs/heads/{self.branch}", check=False).returncode == 0

    def claim_open(self):
        return f"[{self.name}]" in sh(sys.executable, LEDGER_CLI, "status", cwd=self.repo, env=self.env).stdout

    def kept(self):
        assert self.branch_exists() and self.wt.exists() and self.claim_open()


@pytest.fixture
def e(tmp_path):
    return Env(tmp_path)


def test_backend_required_and_help(e):
    e.make_task()
    p = e.close(backend=None)
    assert p.returncode == 2 and "--backend" in p.stderr
    e.kept()
    assert "--backend git|herdr" in sh("bash", SCRIPT, "--help").stdout


def test_git_backend_success_and_idempotent(e):
    e.make_task()
    p = e.close()
    assert p.returncode == 0, p.stderr
    assert "close-out complete" in p.stdout
    assert not e.branch_exists() and not e.wt.exists() and not e.claim_open()
    assert not e.herdr_log.exists()  # headless: no Herdr query at all
    p2 = e.close()
    assert p2.returncode == 0 and "not present" in p2.stdout


def test_stale_fetch_is_unknown_no_deletes(e):
    e.make_task()
    e.git("remote", "set-url", "origin", str(e.tmp / "gone.git"))
    p = e.close()
    assert p.returncode == 3 and "UNKNOWN" in p.stderr and "fetch" in p.stderr
    e.kept()


def test_unmerged_refused(e):
    e.make_task(merged=False)
    p = e.close()
    assert p.returncode == 1 and "not an ancestor" in p.stderr
    e.kept()


def test_foreign_unregistered_worktree_refused(e, tmp_path):
    e.make_task()
    other = tmp_path / "other"; other.mkdir()
    p = e.close(extra=["--worktree", other])
    assert p.returncode == 1 and "not a registered worktree" in p.stderr
    e.kept()
    # registered but for a different branch
    e.git("worktree", "add", "-q", "-b", "sm/other", tmp_path / "wt-other")
    p = e.close(extra=["--worktree", tmp_path / "wt-other"])
    assert p.returncode == 1 and "not sm/t1" in p.stderr
    e.kept()
    # primary checkout is never removable
    p = e.close(extra=["--worktree", e.repo])
    assert p.returncode == 1
    e.kept()


def test_dirty_worktree_kept(e):
    e.make_task()
    (e.wt / "scratch").write_text("wip")
    p = e.close()
    assert p.returncode == 1 and "dirty" in p.stderr
    e.kept(); assert (e.wt / "scratch").exists()


def test_in_progress_merge_kept(e):
    e.make_task()
    gd = e.git("rev-parse", "--absolute-git-dir", cwd=e.wt).stdout.strip()
    (pathlib.Path(gd) / "MERGE_HEAD").write_text(e.git("rev-parse", "HEAD").stdout)
    p = e.close()
    assert p.returncode == 1 and "unfinished git operation" in p.stderr
    e.kept()


@pytest.mark.parametrize("sub", ["status", "worktree", "show-ref", "merge-base"])
def test_unknown_git_query_kept(e, sub):
    e.make_task()
    p = e.close(MOCK_GIT_FAIL=sub)
    assert p.returncode == 3, p.stderr
    assert "UNKNOWN" in p.stderr
    e.kept()


def test_unknown_claim_query_kept(e):
    e.make_task()
    # corrupt ledger => status prints a WARNING => never read as absent
    with open(e.tmp / "claims.jsonl", "a") as f:
        f.write("{garbage\n")
    p = e.close()
    assert p.returncode == 3 and "claim status" in p.stderr
    assert e.branch_exists() and e.wt.exists()
    # unreadable ledger (a directory) => status errors
    (e.tmp / "ldir").mkdir()
    p = e.close(SM_CLAIM_LEDGER=str(e.tmp / "ldir"))
    assert p.returncode == 3
    assert e.branch_exists() and e.wt.exists()


def test_wrong_token_not_false_absent(e):
    e.make_task()
    p = e.close(token="wrong")
    assert p.returncode == 1 and "token does not match" in p.stderr
    e.kept()  # nothing removed before the claim was proven releasable


def test_task_id_exactness_no_substring(e):
    # a claim for "t1-extra" must not be confused with "t1"
    sh(sys.executable, LEDGER_CLI, "claim", "--task-id", "t1-extra", "--owner", "o", cwd=e.repo, env=e.env)
    e.make_task(claim=False)
    p = e.close(token="x")
    assert p.returncode == 0, p.stderr
    assert "not open" in p.stdout
    assert "[t1-extra]" in sh(sys.executable, LEDGER_CLI, "status", cwd=e.repo, env=e.env).stdout


def test_apostrophe_path_is_data(tmp_path):
    e = Env(tmp_path)
    e.make_task(wt=tmp_path / "it's \"a\" $(touch pwned) wt")
    p = e.close()
    assert p.returncode == 0, p.stderr
    assert not e.wt.exists() and not (tmp_path / "pwned").exists() and not pathlib.Path("pwned").exists()


def test_herdr_unavailable_no_git_fallback(e):
    e.make_task()
    e.herdr("echo 'server down' >&2; exit 1")
    p = e.close(backend="herdr")
    assert p.returncode == 3 and "herdr" in p.stderr
    e.kept()


@pytest.mark.parametrize("body", ["echo 'not json'", "echo '{\"id\":\"x\",\"error\":{\"code\":1}}'",
                                  "echo '{\"id\":\"x\",\"result\":{\"workspaces\":\"nope\",\"panes\":[]}}'"])
def test_herdr_malformed_no_git_fallback(e, body):
    e.make_task()
    e.herdr(body)
    p = e.close(backend="herdr")
    assert p.returncode == 3, p.stderr
    e.kept()


def herdr_ok_body(wt, ws="wS1", panes=""):
    return ('case "$1 $2" in\n'
            f'"workspace list") echo \'{{"id":"a","result":{{"workspaces":[{{"workspace_id":"{ws}","worktree":{{"checkout_path":"{wt}"}}}}]}}}}\';;\n'
            f'"pane list") echo \'{{"id":"b","result":{{"panes":[{panes}]}}}}\';;\n'
            '"worktree remove") ' + 'eval "$MOCK_REMOVE";;\n'
            'esac')


def test_herdr_backend_removes_via_workspace(e):
    e.make_task()
    # mock remove actually removes through real git (what herdr would do), without --force
    e.herdr(herdr_ok_body(os.path.realpath(e.wt)))
    p = e.close(backend="herdr", MOCK_REMOVE=f"{REAL_GIT} -C '{e.repo}' worktree remove '{e.wt}'; echo '{{\"id\":\"c\",\"result\":{{}}}}'")
    assert p.returncode == 0, p.stderr
    assert "--workspace wS1" in e.herdr_log.read_text() and "--force" not in e.herdr_log.read_text()
    assert not e.branch_exists() and not e.claim_open()


def test_herdr_foreign_pane_refused(e):
    e.make_task()
    real = os.path.realpath(e.wt)
    e.herdr(herdr_ok_body(real, panes=f'{{"pane_id":"z:p1","workspace_id":"zzz","cwd":"{real}"}}'))
    p = e.close(backend="herdr")
    assert p.returncode == 1 and "pane" in p.stderr
    e.kept()


def test_worktree_removal_failure_keeps_branch_and_claim(e):
    e.make_task()
    e.herdr(herdr_ok_body(os.path.realpath(e.wt)))
    p = e.close(backend="herdr", MOCK_REMOVE="echo boom >&2; exit 1")
    assert p.returncode == 4 and "PARTIAL FAILURE" in p.stderr
    e.kept()
    # same through git backend: wrapper fails `worktree remove` only after preflight (list succeeds)
    # a locked worktree is refused in preflight
    e.git("worktree", "lock", e.wt)
    p = e.close()
    assert p.returncode == 1 and "locked" in p.stderr
    e.kept()


def test_branch_delete_failure_keeps_claim(e):
    e.make_task()
    # hook-free way to make `git branch -d` fail: a git wrapper failing only that subcommand after worktree removal
    p = e.close(MOCK_GIT_FAIL="branch")
    assert p.returncode == 4 and "PARTIAL" in p.stderr and "branch -d" in p.stderr
    assert e.branch_exists() and e.claim_open() and not e.wt.exists()
    p = e.close()  # retry after the transient failure completes the closeout
    assert p.returncode == 0, p.stderr
    assert not e.branch_exists() and not e.claim_open()


def test_branch_absent_but_worktree_persists_not_lost(e):
    e.make_task()
    e.git("worktree", "remove", e.wt)
    e.git("worktree", "add", "-q", "--detach", e.wt)
    p = e.close(extra=["--worktree", e.wt])  # branch exists; detached wt is not for this branch
    assert p.returncode == 1 and "not sm/t1" in p.stderr
    assert e.claim_open()
    # branch gone, wt registered for it by name (unborn): never silently dropped
    e.git("worktree", "remove", "--force", e.wt)
    e.git("worktree", "add", "-q", "--orphan", "-b", "sm/t1b", tmp_wt := e.tmp / "orph")
    p = e.close(extra=["--branch", "sm/t1b", "--worktree", tmp_wt])
    assert p.returncode == 1 and "persists" in p.stderr and tmp_wt.exists()
    assert e.claim_open()


def test_branch_absent_all_known_is_idempotent_closeout(e):
    e.make_task()
    assert e.close().returncode == 0
    e2 = e.close()
    assert e2.returncode == 0 and "not present" in e2.stdout and "not open" in e2.stdout


def test_legacy_mode_unchanged_without_team_env(e):
    e.make_task()
    env = {k: v for k, v in e.env.items() if k != "SM_TEAM_MODE"}
    e.herdr("echo '{\"id\":\"a\",\"result\":{\"workspaces\":[]}}'")
    p = sh("bash", SCRIPT, "--repo", e.repo, "--task-id", e.name, "--owner", "o", "--token", e.token,
           "--base", "origin/main", env=env, check=False)
    assert p.returncode == 0 and "close-out complete" in p.stdout


def test_selfcheck_is_hermetic():
    env = dict(os.environ, PATH="/usr/bin:/bin:/opt/homebrew/bin")
    p = sh("bash", SCRIPT, "--selfcheck", env=env, check=False)
    assert p.returncode == 0 and p.stdout.strip() == "ok", p.stdout + p.stderr


@pytest.mark.parametrize("mode", ["typo", "true", "2", " 1"])
def test_invalid_team_mode_rejected_before_destruction(e, mode):
    e.make_task()
    env = dict(e.env, SM_TEAM_MODE=mode)
    p = sh("bash", SCRIPT, "--repo", e.repo, "--task-id", e.name, "--owner", "o", "--token", "wrong",
           "--base", "origin/main", env=env, check=False)
    assert p.returncode == 2 and "SM_TEAM_MODE" in p.stderr
    e.kept()


def _ws(wt_field):
    return ('case "$1 $2" in\n'
            f'"workspace list") echo \'{{"id":"a","result":{{"workspaces":[{{"workspace_id":"w1","worktree":{wt_field}}}]}}}}\';;\n'
            '"pane list") echo \'{"id":"b","result":{"panes":[]}}\';;\n'
            '"worktree remove") exit 1;;\nesac')


@pytest.mark.parametrize("field", ['{"checkout_path":42}', '{"checkout_path":null}', '{}', '"str"', '[]',
                                   '{"checkout_path":"relative/path"}', '{"checkout_path":""}'])
def test_herdr_malformed_workspace_ownership_is_unknown(e, field):
    e.make_task()
    e.herdr(_ws(field))
    p = e.close(backend="herdr")
    assert p.returncode == 3 and "UNKNOWN" in p.stderr, p.stderr
    e.kept()


@pytest.mark.parametrize("pane", ['{"pane_id":"p","workspace_id":"w1"}', '{"pane_id":"p","workspace_id":"w1","cwd":7}',
                                  '{"pane_id":"p","workspace_id":"w1","cwd":"/x","foreground_cwd":5}'])
def test_herdr_malformed_pane_paths_are_unknown(e, pane):
    e.make_task()
    e.herdr(herdr_ok_body(os.path.realpath(e.wt), panes=pane))
    p = e.close(backend="herdr")
    assert p.returncode == 3 and "pane" in p.stderr, p.stderr
    e.kept()


@pytest.mark.parametrize("location", ["workspace", "pane"])
@pytest.mark.parametrize("workspace_id", ["", " ", "\t"])
def test_blank_herdr_workspace_identity_is_unknown_not_git_fallback(e, location, workspace_id):
    import json
    e.make_task()
    workspaces = [{"workspace_id": workspace_id if location == "workspace" else "w1",
                   "worktree": {"checkout_path": os.path.realpath(e.wt)}}]
    panes = [] if location == "workspace" else [{"pane_id": "p", "workspace_id": workspace_id,
                                                 "cwd": "/elsewhere", "foreground_cwd": None}]
    ws = json.dumps({"result": {"workspaces": workspaces}})
    ps = json.dumps({"result": {"panes": panes}})
    e.herdr(f'''case "$1 $2" in
"workspace list") echo '{ws}';;
"pane list") echo '{ps}';;
*) echo 'destructive command must not run' >&2; exit 99;;
esac''')
    result = e.close(backend="herdr")
    assert result.returncode == 3 and "schema" in result.stderr, result.stderr
    e.kept()


def test_herdr_plain_workspace_is_clean_nonownership(e):
    e.make_task()
    e.herdr('case "$1 $2" in\n"workspace list") echo \'{"id":"a","result":{"workspaces":[{"workspace_id":"w9","worktree":null},{"workspace_id":"w8"}]}}\';;\n'
            '"pane list") echo \'{"id":"b","result":{"panes":[{"pane_id":"p","workspace_id":"w9","cwd":"/elsewhere","foreground_cwd":null}]}}\';;\nesac')
    p = e.close(backend="herdr")
    assert p.returncode == 0, p.stderr
    assert not e.branch_exists() and not e.wt.exists() and not e.claim_open()


def test_owner_must_match_exactly_before_destruction(e):
    e.make_task(claim=False)
    out = sh(sys.executable, LEDGER_CLI, "claim", "--task-id", e.name, "--owner", "o claimed_at=spoof",
             cwd=e.repo, env=e.env).stdout
    tok = re.search(r"token=(\w+)", out).group(1)
    p = e.close(token=tok)
    assert p.returncode == 1 and "not --owner" in p.stderr
    e.kept()


@pytest.mark.parametrize("kind", ["garbage", "broken_symlink", "enotdir", "duplicate", "contradictory_release",
                                  "bad_token", "steal_no_reason"])
def test_unknown_claim_history_no_cleanup(e, kind):
    e.make_task()
    led = e.tmp / "claims.jsonl"
    rec = json.loads(led.read_text().splitlines()[0])
    env = {}
    if kind == "garbage":
        led.open("a").write("{garbage\n")
    elif kind == "broken_symlink":
        led.unlink(); led.symlink_to(e.tmp / "nowhere")
    elif kind == "enotdir":
        (e.tmp / "afile").write_text("x"); env["SM_CLAIM_LEDGER"] = str(e.tmp / "afile" / "claims.jsonl")
    elif kind == "duplicate":
        led.open("a").write(json.dumps(dict(rec, owner="other")) + "\n")
    elif kind == "contradictory_release":
        led.open("a").write(json.dumps({"ev": "released", "task_id": e.name, "owner": "zzz"}) + "\n")
    elif kind == "bad_token":
        led.open("a").write(json.dumps(dict(rec, task_id="u", token="short")) + "\n")
    elif kind == "steal_no_reason":
        led.open("a").write(json.dumps(dict(rec, ev="stolen", task_id="u")) + "\n")
    p = e.close(**env)
    assert p.returncode == 3 and "UNKNOWN" in p.stderr, p.stderr
    assert e.branch_exists() and e.wt.exists()


def test_claim_released_only_after_removal(e):
    e.make_task()
    p = e.close(MOCK_GIT_FAIL="worktree")
    assert p.returncode in (3, 4)
    e.kept()


@pytest.mark.parametrize("pane", [
    '{"pane_id":"p","workspace_id":"w1","cwd":"relative/dir"}',
    '{"pane_id":"p","workspace_id":"w1","cwd":"."}',
    '{"pane_id":"p","workspace_id":"w1","cwd":""}',
    '{"pane_id":"p","workspace_id":"w1","cwd":"/x","foreground_cwd":"rel"}',
    '{"pane_id":"p","workspace_id":"w1","cwd":"/x","foreground_cwd":""}',   # "" refused: null is the absent form
    '{"pane_id":"p","workspace_id":"w1","cwd":"/x","foreground_cwd":[]}',
])
def test_herdr_relative_or_empty_pane_paths_are_unknown_not_nonownership(e, pane):
    e.make_task()
    e.herdr(herdr_ok_body(os.path.realpath(e.wt), panes=pane))
    # even when the caller's CWD would make the relative path resolve inside the worktree
    p = sh("bash", SCRIPT, "--repo", e.repo, "--task-id", e.name, "--owner", "o", "--token", e.token,
           "--base", "origin/main", "--backend", "herdr", cwd=e.wt, env=e.env, check=False)
    assert p.returncode == 3 and "UNKNOWN" in p.stderr and "pane" in p.stderr, p.stderr
    e.kept()


def test_herdr_absolute_cwd_and_null_foreground_still_ok(e):
    e.make_task()
    pane = '{"pane_id":"p","workspace_id":"w1","cwd":"/elsewhere","foreground_cwd":null}'
    e.herdr(herdr_ok_body(os.path.realpath(e.wt), panes=pane))
    p = e.close(backend="herdr", MOCK_REMOVE=f"{REAL_GIT} -C '{e.repo}' worktree remove '{e.wt}'; echo '{{\"id\":\"c\",\"result\":{{}}}}'")
    assert p.returncode == 0, p.stderr


@pytest.mark.parametrize("mode", ["typo", "true", "2", " 1"])
def test_direct_evidence_cli_invalid_mode_no_git_or_cleanup(e, mode):
    e.make_task()
    gitlog = e.tmp / "git.log"
    w = e.bin / "git"
    w.write_text(f"#!/bin/bash\necho \"$@\" >> '{gitlog}'\nexec {REAL_GIT} \"$@\"\n"); w.chmod(0o755)
    e.herdr("echo hi")
    head_before = sh(REAL_GIT, "-C", e.repo, "rev-parse", "refs/remotes/origin/main", check=False).stdout  # bypasses the logging wrapper
    p = sh(sys.executable, ROOT / "bin" / "close-out-evidence.py", "--repo", e.repo, "--task-id", e.name,
           "--owner", "o", "--token", e.token, "--base", "origin/main", "--backend", "git",
           env=dict(e.env, SM_TEAM_MODE=mode), check=False)
    assert p.returncode == 2 and "SM_TEAM_MODE" in p.stderr
    gitlog_text = gitlog.read_text() if gitlog.exists() else ""
    assert gitlog_text == ""  # no git of any kind (fetch/branch/worktree) before validation
    assert e.herdr_log.exists() is False
    e.kept()
    gitlog.unlink(missing_ok=True)
    assert sh(REAL_GIT, "-C", e.repo, "rev-parse", "refs/remotes/origin/main", check=False).stdout == head_before


@pytest.mark.parametrize("team_mode", ["0", "1"])
def test_mark_maker_deferred_observations_stay_clean_through_gate_closeout_and_audit(tmp_path, team_mode):
    env_rig = Env(tmp_path, name="def-e2e")
    env_rig.make_task(merged=True)
    # Target repo has NO .gitignore; mark-maker.sh adds /.secondmate/ to .git/info/exclude
    marker_home = tmp_path / "home"
    marker_home.mkdir()
    run_env = dict(env_rig.env, HOME=str(marker_home), SM_TEAM_MODE=team_mode, SM_FUNES_MEMORY="0")
    sh("bash", ROOT / "bin" / "mark-maker.sh", "--cwd", env_rig.wt, env=run_env)
    sec_dir = env_rig.wt / ".secondmate"
    sec_dir.mkdir()
    (sec_dir / "deferred.md").write_text("- f:1 — pre-existing edge case spotted while reading\n", encoding="utf-8")

    # verify-gate.sh passes cleanly despite .secondmate/deferred.md inside a repo with no .gitignore
    checked_sha = sh(REAL_GIT, "-C", env_rig.wt, "rev-parse", "HEAD", env=run_env).stdout.strip()
    gate_args = [
        "bash", ROOT / "bin" / "verify-gate.sh",
        "--worktree", env_rig.wt,
        "--base", "origin/main" if team_mode == "1" else "main",
        "--checked-sha", checked_sha,
        "--allow", "def-e2e.txt",
    ]
    # Note: make_task merged fast-forward into main before creating wt, so base for diff is HEAD~1
    gate_args[gate_args.index("--base") + 1] = "HEAD~1"
    gp = sh(*gate_args, env=run_env, check=False)
    assert gp.returncode == 0, f"verify-gate failed: {gp.stdout}\n{gp.stderr}"

    # close-out harvests deferred.md into <git-common-dir>/secondmate-deferred/<task>.md before removing wt
    cp = env_rig.close(backend="git", HOME=str(marker_home), SM_TEAM_MODE=team_mode, SM_FUNES_MEMORY="0")
    assert cp.returncode == 0, f"close-out failed: {cp.stdout}\n{cp.stderr}"
    assert not env_rig.wt.exists()
    harvested = env_rig.repo / ".git" / "secondmate-deferred" / "def-e2e.md"
    assert harvested.is_file() and "pre-existing edge case" in harvested.read_text(encoding="utf-8")

    # audit-log.py add --type decision --consume-deferred folds it into audit/decision/ and unlinks staging
    body_file = tmp_path / "decision-body.md"
    body_file.write_text("- completed main task cleanly\n", encoding="utf-8")
    ap = sh(
        sys.executable, ROOT / "bin" / "audit-log.py",
        "add", "--type", "decision", "--task", "def-e2e", "--date", "2026-01-15",
        "--title", "def-e2e: closeout", "--body-file", body_file, "--consume-deferred",
        cwd=env_rig.repo, env=run_env, check=False,
    )
    assert ap.returncode == 0, f"audit-log failed: {ap.stdout}\n{ap.stderr}"
    assert not harvested.exists()
    decision_text = (env_rig.repo / "audit" / "decision" / "2026-01-15--def-e2e.md").read_text(encoding="utf-8")
    assert "## Deferred Out-of-Scope Observations" in decision_text
    assert "pre-existing edge case" in decision_text


@pytest.mark.parametrize("team_mode", ["0", "1"])
def test_closeout_skips_fifo_deferred_without_blocking(tmp_path, team_mode):
    env_rig = Env(tmp_path, name="def-fifo")
    env_rig.make_task(merged=True)
    marker_home = tmp_path / "home"
    marker_home.mkdir()
    run_env = dict(env_rig.env, HOME=str(marker_home), SM_TEAM_MODE=team_mode, SM_FUNES_MEMORY="0")
    sh("bash", ROOT / "bin" / "mark-maker.sh", "--cwd", env_rig.wt, env=run_env)
    sec_dir = env_rig.wt / ".secondmate"
    sec_dir.mkdir()
    os.mkfifo(str(sec_dir / "deferred.md"))

    p = subprocess.run(
        ["bash", str(SCRIPT), "--repo", str(env_rig.repo), "--task-id", env_rig.name, "--owner", "o",
         "--token", env_rig.token, "--base", "origin/main", "--backend", "git"],
        env=run_env, capture_output=True, text=True, timeout=15,
    )
    assert p.returncode == 0, f"FIFO blocked or failed close-out: {p.stdout}\n{p.stderr}"
    assert not (env_rig.repo / ".git" / "secondmate-deferred" / "def-fifo.md").exists()
