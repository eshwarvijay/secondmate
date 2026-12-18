"""merge-queue.py + merge-sequencer.sh SM_MERGE_QUEUE / SM_TEAM_MODE tests. A real mock `gh` executable (python, on PATH)
serves scripted GraphQL/PR answers and logs every argv; nothing touches GitHub."""
import json, os, pathlib, subprocess, sys, textwrap
import pytest
from conftest import ROOT

HEAD = "a" * 40
MERGE = "b" * 40
FAKE_GH = '''#!%(py)s
import json, os, subprocess, sys
D = os.environ["FAKE_GH_DIR"]
def rd(n, default=None):
    try: return json.load(open(os.path.join(D, n)))
    except FileNotFoundError: return default
def wr(n, v): json.dump(v, open(os.path.join(D, n), "w"))
a = sys.argv[1:]
with open(os.path.join(D, "calls.jsonl"), "a") as f: f.write(json.dumps(a) + "\\n")
S = rd("state.json", {})
if a[:2] == ["auth", "status"]: sys.exit(0)
if a[:2] == ["repo", "view"]:
    if S.get("repo_fail"): sys.stderr.write("boom\\n"); sys.exit(1)
    print(json.dumps({"nameWithOwner": "own/repo"})); sys.exit(0)
if a[:2] == ["api", "graphql"]:
    if S.get("gql_fail"): sys.stderr.write("HTTP 502\\n"); sys.exit(1)
    n = (rd("gql.n", 0)); wr("gql.n", n + 1)
    if S.get("gql_raw") is not None: print(S["gql_raw"]); sys.exit(0)
    dyn = S.get("dynamic")
    if dyn:
        st = rd("dyn.json", {"enq": 0, "polls": 0, "merged": None})
        hp = os.path.join(D, "head")
        pr = {"state": "OPEN", "headRefOid": open(hp).read().strip() if os.path.exists(hp) else "0" * 40, "baseRefName": "main", "mergeCommit": None, "mergeQueueEntry": None}
        if st["enq"]:
            st["polls"] += 1
            if D and S["dynamic"].get("never_merge"): pr["mergeQueueEntry"] = {"id": "E", "state": "QUEUED"}
            elif st["polls"] < 2: pr["mergeQueueEntry"] = {"id": "E", "state": "QUEUED"}
            else:
                O = dyn["origin"]; env = dict(os.environ, GIT_AUTHOR_NAME="gh", GIT_AUTHOR_EMAIL="g@x", GIT_COMMITTER_NAME="gh", GIT_COMMITTER_EMAIL="g@x")
                if not st["merged"]:
                    # the queue merges onto a base that MOVED (BEHIND): add an unrelated commit first
                    b = subprocess.check_output(["git", "--git-dir", O, "rev-parse", "refs/heads/main"], text=True).strip()
                    bt = subprocess.check_output(["git", "--git-dir", O, "rev-parse", b + "^{tree}"], text=True).strip()
                    b2 = subprocess.check_output(["git", "--git-dir", O, "commit-tree", bt, "-p", b, "-m", "other colleague merged"], text=True, env=env).strip()
                    subprocess.check_call(["git", "--git-dir", O, "update-ref", "refs/heads/main", b2, b]); b = b2
                    h = pr["headRefOid"]
                    t = subprocess.check_output(["git", "--git-dir", O, "merge-tree", "--write-tree", b, h], text=True, env=env).split()[0]
                    m = subprocess.check_output(["git", "--git-dir", O, "commit-tree", t, "-p", b, "-p", h, "-m", "Merge pull request"], text=True, env=env).strip()
                    subprocess.check_call(["git", "--git-dir", O, "update-ref", "refs/heads/main", m, b])
                    st["merged"] = m
                pr["state"] = "MERGED"; pr["mergeCommit"] = {"oid": st["merged"]}
        wr("dyn.json", st)
    else:
        seq = S.get("pr_seq", [])
        pr = seq[min(n, len(seq) - 1)] if seq else None
    print(json.dumps({"data": {"repository": {"mergeQueue": S.get("queue", {"id": "MQ", "configuration": {"mergeMethod": "MERGE"}}), "pullRequest": pr}}}))
    sys.exit(0)
if a[:2] == ["pr", "view"]:
    if "mergeStateStatus" in a[-1] : print(json.dumps({"mergeStateStatus": S.get("mss", "BEHIND")})); sys.exit(0)
if a[:2] == ["pr", "merge"]:
    if S.get("merge_rc"): sys.stderr.write(S.get("merge_err", "not mergeable: approvals required") + "\\n"); sys.exit(1)
    if S.get("dynamic"):
        st = rd("dyn.json", {"enq": 0, "polls": 0, "merged": None}); st["enq"] = 1; wr("dyn.json", st)
    print("will be added to the merge queue"); sys.exit(0)
if S.get("dynamic"):
    O = S["dynamic"]["origin"]
    if a[:2] == ["pr", "list"]:
        print("[]"); sys.exit(0)
    if a[:2] == ["pr", "create"]:
        hd = a[a.index("--head") + 1]
        h = subprocess.check_output(["git", "--git-dir", O, "rev-parse", "refs/heads/" + hd], text=True).strip()
        open(os.path.join(D, "head"), "w").write(h); print("https://github.com/own/repo/pull/42"); sys.exit(0)
sys.stderr.write("fake gh: unexpected call: %%s\\n" %% a); sys.exit(1)
'''


@pytest.fixture
def fake(tmp_path):
    d = tmp_path / "fake"; d.mkdir()
    bindir = tmp_path / "bin"; bindir.mkdir()
    g = bindir / "gh"; g.write_text(FAKE_GH % {"py": sys.executable}); g.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_GH_DIR": str(d), "SM_QUEUE_GRACE": "0"}

    class F:
        def __init__(s): s.env, s.dir = env, d
        def set(s, **kw): (d / "state.json").write_text(json.dumps(kw))
        def calls(s):
            p = d / "calls.jsonl"
            return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
        def merges(s): return [c for c in s.calls() if c[:2] == ["pr", "merge"]]
    return F()


def pr(state="OPEN", head=HEAD, base="main", oid=None, entry=None):
    return {"state": state, "headRefOid": head, "baseRefName": base,
            "mergeCommit": {"oid": oid} if oid else None,
            "mergeQueueEntry": {"id": "E", "state": entry} if entry else None}


def mq(fake, *args, cwd=None):
    return subprocess.run([sys.executable, str(ROOT / "bin" / "merge-queue.py"), *map(str, args)],
                          capture_output=True, text=True, env=fake.env, cwd=cwd or fake.dir)


def merge(fake, timeout=5, interval=0, **kw):
    return mq(fake, "merge", "--repo", fake.dir, "--base", "main", "--pr", 42, "--head", kw.get("head", HEAD),
              "--timeout", timeout, "--interval", interval, "--grace", 0)


def test_discover_ok(fake):
    fake.set()
    r = mq(fake, "discover", "--repo", fake.dir, "--base", "main")
    assert r.returncode == 0, r.stderr


def test_absent_queue_refused(fake):
    fake.set(queue=None)
    r = mq(fake, "discover", "--repo", fake.dir, "--base", "main")
    assert r.returncode == 12 and "no GitHub merge queue" in r.stderr
    assert merge(fake).returncode == 12 and not fake.merges()


def test_squash_config_refused(fake):
    fake.set(queue={"id": "MQ", "configuration": {"mergeMethod": "SQUASH"}}, pr_seq=[pr()])
    r = merge(fake)
    assert r.returncode == 12 and "SQUASH" in r.stderr and not fake.merges()


@pytest.mark.parametrize("st", [dict(gql_fail=True), dict(gql_raw="not json"), dict(gql_raw='{"data":{}}'),
                                dict(queue={"id": "x"}, pr_seq=[pr()]), dict(repo_fail=True)])
def test_api_failure_or_malformed_fails_closed(fake, st):
    fake.set(**st)
    r = merge(fake)
    assert r.returncode == 9 and not fake.merges() and "MERGED" not in r.stdout


def test_moved_head_and_base_refused(fake):
    fake.set(pr_seq=[pr(head="c" * 40)])
    assert merge(fake).returncode == 12 and not fake.merges()
    fake.set(pr_seq=[pr(base="dev")])
    assert merge(fake).returncode == 12 and not fake.merges()


def test_dirty_conflict_refused(fake):
    fake.set(pr_seq=[pr()], mss="DIRTY")
    r = merge(fake)
    assert r.returncode == 12 and "DIRTY" in r.stderr and not fake.merges()


def test_behind_succeeds_after_queue_merged_with_exact_flags(fake):
    fake.set(mss="BEHIND", pr_seq=[pr(), pr(entry="QUEUED"), pr(entry="AWAITING_CHECKS"), pr("MERGED", oid=MERGE)])
    r = merge(fake)
    assert r.returncode == 0 and r.stdout.strip() == "MERGED " + MERGE, r.stderr
    assert fake.merges() == [["pr", "merge", "42", "--match-head-commit", HEAD]]
    flat = " ".join(" ".join(c) for c in fake.calls())
    for bad in ("--admin", "--auto", "--squash", "--rebase", "--merge ", "--delete-branch", "--disable-auto"):
        assert bad not in flat


def test_enqueue_exit0_is_not_success_and_timeout_leaves_queued(fake):
    fake.set(pr_seq=[pr(), pr(entry="QUEUED")])
    r = merge(fake, timeout=0)
    assert r.returncode == 11 and "MERGED" not in r.stdout
    r = merge(fake, timeout=1, interval=1)
    assert r.returncode == 11 and "not cancelled" in r.stderr
    assert not any("--disable-auto" in c or c[:2] == ["pr", "close"] for c in fake.calls())


def test_resume_queued_does_not_reenqueue(fake):
    fake.set(pr_seq=[pr(entry="QUEUED"), pr("MERGED", oid=MERGE)])
    r = merge(fake)
    assert r.returncode == 0 and not fake.merges()


def test_ejection_after_grace_exit10(fake):
    fake.set(pr_seq=[pr(entry="QUEUED"), pr(), pr()])
    r = merge(fake)
    assert r.returncode == 10 and "no merge-queue entry" in r.stderr


def test_enqueue_never_appearing_exit10(fake):
    fake.set(pr_seq=[pr()])
    r = merge(fake)
    assert r.returncode == 10 and len(fake.merges()) == 1


def test_closed_pr_exit10(fake):
    fake.set(pr_seq=[pr(entry="QUEUED"), pr("CLOSED")])
    assert merge(fake).returncode == 10


def test_already_merged_idempotent(fake):
    fake.set(pr_seq=[pr("MERGED", oid=MERGE)])
    r = merge(fake)
    assert r.returncode == 0 and r.stdout.strip() == "MERGED " + MERGE and not fake.merges()


def test_merged_without_valid_oid_is_not_success(fake):
    fake.set(pr_seq=[pr("MERGED", oid="zz")])
    r = merge(fake, timeout=0)
    assert r.returncode == 9 and "MERGED " not in r.stdout


def test_queue_submit_error_refused(fake):
    fake.set(pr_seq=[pr()], merge_rc=1, mss="BLOCKED")
    r = merge(fake)
    assert r.returncode == 12 and "approvals required" in r.stderr


# ------------------------------- sequencer wiring (real script, local origin, mock gh) -------------------------------

def git(*a, cwd=None):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}).stdout.strip()


@pytest.fixture
def seq(tmp_path, fake):
    origin = tmp_path / "origin.git"; git("init", "-q", "--bare", "-b", "main", str(origin))
    prim = tmp_path / "prim"; git("init", "-q", "-b", "main", str(prim))
    (prim / "file.txt").write_text("base\n"); (prim / "audit").mkdir()
    git("add", ".", cwd=prim); git("commit", "-qm", "init", cwd=prim)
    git("config", "url.%s.insteadOf" % origin, "https://github.com/own/repo.git", cwd=prim)
    git("remote", "add", "origin", "https://github.com/own/repo.git", cwd=prim)
    git("push", "-q", "origin", "main", cwd=prim)
    wt = tmp_path / "wt"; git("worktree", "add", "-q", str(wt), "-b", "sm/task1", "main", cwd=prim)
    (wt / "feat.txt").write_text("x\n"); git("add", ".", cwd=wt); git("commit", "-qm", "feat", cwd=wt)
    sha = git("rev-parse", "HEAD", cwd=wt)
    ledger = tmp_path / "holds.jsonl"; ledger.write_text("")
    henv = {**os.environ, "SM_HOLD_LEDGER": str(ledger)}
    o = subprocess.run([sys.executable, str(ROOT / "bin/hold.py"), "hold", "--task", "sm/task1", "--q", "merge?", "--sha", sha],
                       capture_output=True, text=True, env=henv, check=True).stdout.splitlines()
    hid = o[0]; tok = [l for l in o if l.startswith("token: ")][0][7:]
    subprocess.run([sys.executable, str(ROOT / "bin/hold.py"), "answer", hid, "--token", tok, "--a", "yes", "--sha", sha],
                   capture_output=True, text=True, env=henv, check=True)
    # 'BEHIND': origin main moves after the PR is built
    class S: pass
    s = S(); s.origin, s.prim, s.wt, s.sha, s.hid, s.tmp = origin, prim, wt, sha, hid, tmp_path
    (tmp_path / "t").mkdir()
    s.env = {**fake.env, "SM_HOLD_LEDGER": str(ledger), "SM_PR_POLL_INTERVAL": "0", "TMPDIR": str(tmp_path / "t")}
    s.fake = fake

    def run(*extra, env=None):
        return subprocess.run(["bash", str(ROOT / "bin/merge-sequencer.sh"), "--repo", str(prim), "--worktree", str(wt),
                               "--branch", "sm/task1", "--base", "main", "--checked-sha", sha, "--wait-timeout", "5",
                               "--hold-id", hid, *extra], capture_output=True, text=True, env={**s.env, **(env or {})})
    s.run = run
    return s


def test_team_mode_refuses_direct_and_disabled_queue(seq):
    seq.fake.set()
    r = seq.run(env={"SM_TEAM_MODE": "1"})            # no --via-pr
    assert r.returncode == 2 and "requires --via-pr" in r.stderr
    r = seq.run("--direct", env={"SM_TEAM_MODE": "1", "SM_MERGE_VIA_PR": "0"})
    assert r.returncode == 2
    r = seq.run("--via-pr", env={"SM_TEAM_MODE": "1", "SM_MERGE_QUEUE": "0"})
    assert r.returncode == 2 and "merge queue" in r.stderr
    assert seq.fake.calls() == [] and git("rev-parse", "main", cwd=seq.origin) == git("rev-parse", "main", cwd=seq.prim)


def test_queue_without_via_pr_refused(seq):
    r = seq.run(env={"SM_MERGE_QUEUE": "1"})
    assert r.returncode == 2 and seq.fake.calls() == []


@pytest.mark.parametrize("st", [dict(queue=None), dict(queue={"id": "M", "configuration": {"mergeMethod": "SQUASH"}}), dict(gql_fail=True)])
def test_queue_precheck_refuses_before_side_effects(seq, st):
    seq.fake.set(**st)
    before = git("rev-parse", "main", cwd=seq.origin)
    r = seq.run("--via-pr", env={"SM_MERGE_QUEUE": "1"})
    assert r.returncode == 2 and "nothing was touched" in r.stderr, r.stderr
    assert git("rev-parse", "main", cwd=seq.origin) == before
    assert not [c for c in seq.fake.calls() if c[:2] in (["pr", "create"], ["pr", "merge"])]
    assert not (seq.prim / ".secondmate").exists()


def test_team_mode_end_to_end_queue_merge_behind(seq):
    seq.fake.set(dynamic={"origin": str(seq.origin)})
    r = seq.run("--via-pr", env={"SM_TEAM_MODE": "1", "SM_PR_TIMEOUT": "30"})
    assert r.returncode == 0, (r.stdout, r.stderr)
    merged = git("rev-parse", "main", cwd=seq.origin)
    assert f"as {merged} " in r.stdout and "via PR #42" in r.stdout
    git("merge-base", "--is-ancestor", seq.sha, merged, cwd=seq.origin)
    (m,) = seq.fake.merges()
    assert m[:4] == ["pr", "merge", "42", "--match-head-commit"] and len(m) == 5
    flat = " ".join(" ".join(c) for c in seq.fake.calls())
    assert "pr checks" not in flat and "--admin" not in flat and "--auto" not in flat and "--merge " not in flat
    assert git("rev-parse", "main", cwd=seq.prim) == merged                      # local fast-forwarded
    assert subprocess.run(["git", "--git-dir", str(seq.origin), "rev-parse", "--verify", "-q", "refs/heads/sm-pr/task1"]).returncode != 0


def test_queue_timeout_reports_no_success(seq):
    # queued forever
    seq.fake.set(dynamic={"origin": str(seq.origin), "never_merge": True})
    r = seq.run("--via-pr", "--pr-timeout", "0", env={"SM_MERGE_QUEUE": "1"})
    assert r.returncode == 11, (r.stdout, r.stderr)
    assert "merged " not in r.stdout
    assert git("rev-parse", "main", cwd=seq.origin) == git("rev-parse", "main", cwd=seq.prim)
    assert subprocess.run(["git", "--git-dir", str(seq.origin), "rev-parse", "--verify", "-q", "refs/heads/sm-pr/task1"]).returncode == 0  # left queued
