"""merge-queue.py + merge-sequencer.sh SM_MERGE_QUEUE / SM_TEAM_MODE tests. A real mock `gh` executable (python, on PATH)
serves scripted GraphQL/PR answers and logs every argv; nothing touches GitHub."""
import json, os, pathlib, subprocess, sys, textwrap
import pytest
from conftest import ROOT

HEAD = "a" * 40
MERGE = "b" * 40
FAKE_GH = '''#!%(py)s
import json, os, subprocess, sys, time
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
    if S.get("repo_hang"): time.sleep(5)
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
                pr["state"] = "MERGED"; pr["mergeCommit"] = {"oid": dyn.get("report_oid", st["merged"])}
        wr("dyn.json", st)
    else:
        seq = S.get("pr_seq", [])
        pr = seq[min(n, len(seq) - 1)] if seq else None
    queues = S.get("queue_seq")
    q = queues[min(n, len(queues) - 1)] if queues else S.get("queue", {"id": "MQ", "configuration": {"mergeMethod": "MERGE"}})
    print(json.dumps({"data": {"repository": {"mergeQueue": q, "pullRequest": pr}}}))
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
        state = a[a.index("--state") + 1]; st = rd("dyn.json", {})
        if state == "merged" and S.get("merged_query_fail"): sys.exit(1)
        if state == "merged" and S.get("merged_history_raw") is not None:
            print(S["merged_history_raw"]); sys.exit(0)
        hp = os.path.join(D, "head")
        rows = []
        if os.path.exists(hp) and ((state == "merged" and st.get("merged")) or (state == "open" and not st.get("merged"))):
            rows = [{"number": 42, "headRefOid": open(hp).read().strip(), "mergeCommit": {"oid": st.get("merged")}}]
        print(json.dumps(rows)); sys.exit(0)
    if a[:2] == ["pr", "create"]:
        if S.get("create_fail"): sys.stderr.write("create result UNKNOWN\\n"); sys.exit(1)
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
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_GH_DIR": str(d), "SM_QUEUE_GRACE": "0",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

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


def test_queue_policy_is_revalidated_after_enqueue(fake):
    fake.set(pr_seq=[pr(), pr("MERGED", oid=MERGE)], queue_seq=[
        {"id": "MQ", "configuration": {"mergeMethod": "MERGE"}},
        {"id": "MQ", "configuration": {"mergeMethod": "SQUASH"}},
    ])
    r = merge(fake)
    assert r.returncode == 12 and "SQUASH" in r.stderr and "MERGED " not in r.stdout


@pytest.mark.parametrize("key,value", [
    ("mergeQueueEntry", {}), ("mergeQueueEntry", False),
    ("mergeQueueEntry", {"id": "E", "state": False}),
    ("mergeQueueEntry", {"id": "", "state": "QUEUED"}),
    ("mergeQueueEntry", {"id": "E", "state": "FUTURE_UNKNOWN_STATE"}),
    ("mergeCommit", False),
])
def test_unknown_queue_schema_is_not_absence_or_success(fake, key, value):
    record = pr()
    record[key] = value
    fake.set(pr_seq=[record])
    r = merge(fake)
    assert r.returncode == 9 and not fake.merges() and "MERGED " not in r.stdout


@pytest.mark.parametrize("key", ["mergeCommit", "mergeQueueEntry"])
def test_missing_queue_fields_fail_closed(fake, key):
    record = pr()
    del record[key]
    fake.set(pr_seq=[record])
    assert merge(fake).returncode == 9 and not fake.merges()


def test_unmergeable_entry_is_not_reported_as_pending_or_merged(fake):
    fake.set(pr_seq=[pr(entry="UNMERGEABLE")])
    r = merge(fake)
    assert r.returncode == 10 and "UNMERGEABLE" in r.stderr and not fake.merges()


def test_hung_gh_is_bounded_and_unknown(fake):
    fake.set(repo_hang=True)
    r = merge(fake, timeout=0)
    assert r.returncode == 9 and "timed out" in r.stderr and not fake.merges()


def test_invalid_queue_timing_is_usage_not_traceback(fake):
    fake.env["SM_QUEUE_GRACE"] = "bad"
    r = mq(fake, "merge", "--repo", fake.dir, "--base", "main", "--pr", 42, "--head", HEAD)
    assert r.returncode == 2 and "Traceback" not in r.stderr and not fake.calls()
    fake.env["SM_QUEUE_GRACE"] = "0"
    assert merge(fake, timeout=-1).returncode == 2 and not fake.calls()


# ------------------------------- sequencer wiring (real script, local origin, mock gh) -------------------------------

def git(*a, cwd=None):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}).stdout.strip()


@pytest.fixture
def seq(tmp_path, fake):
    origin = tmp_path / "origin.git"; git("init", "-q", "--bare", "-b", "main", str(origin))
    prim = tmp_path / "prim"; git("init", "-q", "-b", "main", str(prim))
    # Sequencer-created PR worktrees share this repository config. Never rely on
    # the developer's global identity (fresh hosted runners have none).
    git("config", "user.name", "t", cwd=prim)
    git("config", "user.email", "t@x", cwd=prim)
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
    s.env = {**fake.env, "SM_ALLOWED_PATHS": "feat.txt", "SM_HOLD_LEDGER": str(ledger), "SM_PR_POLL_INTERVAL": "0", "TMPDIR": str(tmp_path / "t")}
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
    assert not (seq.prim / "audit/merge-ledger.jsonl").exists()
    records = list((seq.prim / "audit/events/merge").glob("*.json"))
    assert len(records) == 1
    record = json.loads(records[0].read_text())
    assert record["reason_code"] == "SUCCESS" and record["merged_sha"] == merged
    assert record["checked_sha"] == seq.sha and record["pr"] == 42
    assert subprocess.run(["git", "--git-dir", str(seq.origin), "rev-parse", "--verify", "-q", "refs/heads/sm-pr/task1"]).returncode != 0


def test_queue_timeout_reports_no_success(seq):
    # queued forever
    seq.fake.set(dynamic={"origin": str(seq.origin), "never_merge": True})
    r = seq.run("--via-pr", "--pr-timeout", "0", env={"SM_MERGE_QUEUE": "1"})
    assert r.returncode == 11, (r.stdout, r.stderr)
    assert "merged " not in r.stdout
    assert git("rev-parse", "main", cwd=seq.origin) == git("rev-parse", "main", cwd=seq.prim)
    assert subprocess.run(["git", "--git-dir", str(seq.origin), "rev-parse", "--verify", "-q", "refs/heads/sm-pr/task1"]).returncode == 0  # left queued


def test_team_requires_scope_and_separate_audit_approval(seq):
    seq.fake.set()
    r = seq.run("--via-pr", env={"SM_TEAM_MODE": "1", "SM_ALLOWED_PATHS": ""})
    assert r.returncode == 2 and "declared scope" in r.stderr and not seq.fake.calls()
    r = seq.run("--via-pr", "--audit-followup", env={"SM_TEAM_MODE": "1"})
    assert r.returncode == 2 and "own reviewed SHA" in r.stderr and not seq.fake.calls()


def test_sequencer_forwards_explicit_scope_and_refuses_drift(seq):
    seq.fake.set(dynamic={"origin": str(seq.origin)})
    r = seq.run("--via-pr", "--allow", "other.txt", env={"SM_TEAM_MODE": "1"})
    assert r.returncode == 1 and "scope drift" in r.stderr
    assert not seq.fake.merges() and not [c for c in seq.fake.calls() if c[:2] == ["pr", "create"]]
    assert not (seq.prim / "audit/merge-ledger.jsonl").exists()
    record = json.loads(next((seq.prim / "audit/events/merge").glob("*.json")).read_text())
    assert record["reason_code"] == "GATE_REFUSE"


def test_explicit_scope_overrides_environment(seq):
    seq.fake.set(dynamic={"origin": str(seq.origin)})
    r = seq.run("--via-pr", "--allow", "feat.txt", env={"SM_TEAM_MODE": "1", "SM_ALLOWED_PATHS": "other.txt"})
    assert r.returncode == 0, r.stderr


def test_explicit_hold_ledger_still_checks_target_repo_events(seq):
    d = seq.prim / "audit/events/hold"; d.mkdir(parents=True)
    (d / "new-bad.json").write_text("{broken")
    seq.fake.set(dynamic={"origin": str(seq.origin)})
    r = seq.run("--via-pr", env={"SM_TEAM_MODE": "1"})
    assert r.returncode == 1 and "hold" in r.stderr and not seq.fake.merges()
    assert seq.wt.exists()


def test_already_merged_resumption_does_not_enqueue_again(seq):
    seq.fake.set(dynamic={"origin": str(seq.origin)})
    r = seq.run("--via-pr", env={"SM_TEAM_MODE": "1"})
    assert r.returncode == 0, r.stderr
    r = seq.run("--via-pr", env={"SM_TEAM_MODE": "1"})
    assert r.returncode == 0, r.stderr
    assert "already MERGED" in r.stderr and len(seq.fake.merges()) == 1


@pytest.mark.parametrize("shape", ["extra-commit", "unreviewed-base", "wrong-merge-tree"])
def test_already_merged_extra_work_is_not_reviewed_success(seq, shape):
    base = git("rev-parse", "main", cwd=seq.prim)
    tree = git("rev-parse", seq.sha + "^{tree}", cwd=seq.prim)
    pinned = git("commit-tree", tree, "-p", base, "-p", seq.sha, "-m", "pinned task", cwd=seq.prim)
    builder = seq.tmp / "builder"
    git("worktree", "add", "-q", "--detach", str(builder), base if shape == "unreviewed-base" else pinned, cwd=seq.prim)
    (builder / "unreviewed.txt").write_text("not approved by the task hold\n")
    git("add", ".", cwd=builder); git("commit", "-qm", "extra unreviewed work", cwd=builder)
    if shape == "unreviewed-base":
        git("merge", "--no-ff", seq.sha, "-m", "task atop unreviewed work", cwd=builder)
    head = git("rev-parse", "HEAD", cwd=builder)
    tree = git("rev-parse", head + "^{tree}", cwd=builder)
    if shape == "wrong-merge-tree":
        head = git("commit-tree", tree, "-p", base, "-p", seq.sha, "-m", "unreviewed merge resolution", cwd=seq.prim)
    merged = git("commit-tree", tree, "-p", base, "-p", head, "-m", "external merge", cwd=seq.prim)
    git("push", "origin", f"{merged}:refs/heads/main", f"{head}:refs/heads/sm-pr/task1", cwd=seq.prim)
    (seq.fake.dir / "dyn.json").write_text(json.dumps({"enq": 0, "polls": 0, "merged": merged}))
    (seq.fake.dir / "head").write_text(head)
    seq.fake.set(dynamic={"origin": str(seq.origin)})
    result = seq.run("--via-pr", env={"SM_TEAM_MODE": "1"})
    assert result.returncode == 12 and "not exactly" in result.stderr, (result.stdout, result.stderr)
    assert not seq.fake.merges() and seq.wt.exists()
    assert git("rev-parse", "sm/task1", cwd=seq.prim) == seq.sha
    assert git("rev-parse", "refs/heads/sm-pr/task1", cwd=seq.origin) == head
    records = list((seq.prim / "audit/events/merge").glob("*.json"))
    assert all(json.loads(p.read_text())["reason_code"] != "SUCCESS" for p in records)


def test_already_merged_empty_unreviewed_second_parent_is_not_exact_sha(seq):
    base = git("rev-parse", "main", cwd=seq.prim)
    tree = git("rev-parse", seq.sha + "^{tree}", cwd=seq.prim)
    extra = git("commit-tree", tree, "-p", seq.sha, "-m", "empty unreviewed task commit", cwd=seq.prim)
    head = git("commit-tree", tree, "-p", base, "-p", extra, "-m", "unpinned task merge", cwd=seq.prim)
    merged = git("commit-tree", tree, "-p", base, "-p", head, "-m", "external merge", cwd=seq.prim)
    git("push", "origin", f"{merged}:refs/heads/main", f"{head}:refs/heads/sm-pr/task1", cwd=seq.prim)
    (seq.fake.dir / "dyn.json").write_text(json.dumps({"enq": 0, "polls": 0, "merged": merged}))
    (seq.fake.dir / "head").write_text(head)
    seq.fake.set(dynamic={"origin": str(seq.origin)})
    result = seq.run("--via-pr", env={"SM_TEAM_MODE": "1"})
    assert result.returncode == 12 and "not exactly" in result.stderr, (result.stdout, result.stderr)
    assert not seq.fake.merges() and seq.wt.exists()
    assert git("rev-parse", "sm/task1", cwd=seq.prim) == seq.sha
    assert git("rev-parse", "refs/heads/sm-pr/task1", cwd=seq.origin) == head
    assert all(json.loads(p.read_text())["reason_code"] != "SUCCESS"
               for p in (seq.prim / "audit/events/merge").glob("*.json"))


@pytest.mark.parametrize("stage", ["body", "create"])
def test_post_push_pr_creation_uncertainty_retains_remote_branch(seq, stage):
    seq.fake.set(dynamic={"origin": str(seq.origin)}, create_fail=stage == "create")
    env = {"SM_TEAM_MODE": "1"}
    if stage == "body":
        bindir = seq.tmp / "python-fault"; bindir.mkdir()
        script = bindir / "python3"
        script.write_text(f'''#!{sys.executable}
import os, sys
if len(sys.argv) > 2 and sys.argv[1] == "-" and sys.argv[2].endswith("/body.md"): sys.exit(1)
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
''')
        script.chmod(0o755)
        env["PATH"] = f"{bindir}:{seq.env['PATH']}"
    result = seq.run("--via-pr", env=env)
    assert result.returncode == 9 and "retains the remote branch" in result.stderr, result.stderr
    assert seq.wt.exists() and not seq.fake.merges()
    assert git("rev-parse", "refs/heads/sm-pr/task1", cwd=seq.origin)
    assert "merged sm/task1 ->" not in result.stdout


@pytest.mark.parametrize("state", [{"merged_query_fail": True}, {"merged_history_raw": '[{"number":42}]'}])
def test_merged_lookup_unknown_is_not_absence(seq, state):
    seq.fake.set(dynamic={"origin": str(seq.origin)}, **state)
    r = seq.run("--via-pr", env={"SM_MERGE_QUEUE": "1"})
    assert r.returncode == 9 and "history" in r.stderr
    assert not [c for c in seq.fake.calls() if c[:2] in (["pr", "create"], ["pr", "merge"])]


def install_git_fault(seq, fault):
    import shutil
    real_git = shutil.which("git")
    bindir = seq.tmp / "git-fault"; bindir.mkdir()
    script = bindir / "git"
    script.write_text(f'''#!{sys.executable}
import json, os, pathlib, subprocess, sys
real = {real_git!r}; a = sys.argv[1:]; fault = {fault!r}
p = pathlib.Path(os.environ["FAKE_GH_DIR"]) / "dyn.json"
st = json.loads(p.read_text()) if p.exists() else {{}}
if st.get("merged"):
    if fault == "fetch" and "fetch" in a: sys.exit(128)
    if fault == "ancestry" and "merge-base" in a and "--is-ancestor" in a: sys.exit(128)
    if fault == "ls-remote" and "ls-remote" in a: sys.exit(128)
    if fault == "delete" and "push" in a and "--delete" in a: sys.exit(128)
    if fault == "malformed-remote" and "ls-remote" in a:
        print(" "); sys.exit(0)
    if fault == "move-at-delete" and "push" in a and "--delete" in a:
        subprocess.check_call([real, "--git-dir", {str(seq.origin)!r}, "update-ref", "refs/heads/sm-pr/task1", st["merged"]])
    if fault == "moved" and "ls-remote" in a:
        subprocess.check_call([real, "--git-dir", {str(seq.origin)!r}, "update-ref", "refs/heads/sm-pr/task1", st["merged"]])
    if fault == "record" and "fetch" in a:
        d = pathlib.Path({str(seq.prim / "audit/events")!r}); d.mkdir(parents=True, exist_ok=True)
        (d / "merge").write_text("blocked")
os.execv(real, [real, *a])
''')
    script.chmod(0o755)
    return {"PATH": f"{bindir}:{seq.env['PATH']}", "SM_TEAM_MODE": "1"}


@pytest.mark.parametrize("fault,code", [("fetch", 9), ("ancestry", 9), ("ls-remote", 9), ("malformed-remote", 9), ("delete", 9), ("moved", 12), ("move-at-delete", 9)])
def test_post_merge_uncertainty_retains_resources_without_success(seq, fault, code):
    seq.fake.set(dynamic={"origin": str(seq.origin)})
    r = seq.run("--via-pr", env=install_git_fault(seq, fault))
    assert r.returncode == code, (r.stdout, r.stderr)
    assert "merged sm/task1 ->" not in r.stdout
    assert seq.wt.exists() and git("rev-parse", "sm/task1", cwd=seq.prim) == seq.sha
    assert git("rev-parse", "refs/heads/sm-pr/task1", cwd=seq.origin)
    records = list((seq.prim / "audit/events/merge").glob("*.json"))
    assert all(json.loads(p.read_text())["reason_code"] != "SUCCESS" for p in records)


@pytest.mark.parametrize("reported", ["f" * 40, "reviewed-head"])
def test_missing_or_wrong_observed_merge_commit_never_cleans_up(seq, reported):
    seq.fake.set(dynamic={"origin": str(seq.origin), "report_oid": seq.sha if reported == "reviewed-head" else reported})
    r = seq.run("--via-pr", env={"SM_TEAM_MODE": "1"})
    assert r.returncode in (9, 12), r.stderr
    assert "merged sm/task1 ->" not in r.stdout and seq.wt.exists()
    assert git("rev-parse", "refs/heads/sm-pr/task1", cwd=seq.origin)


def test_team_event_write_failure_does_not_report_completion_or_fall_back(seq):
    seq.fake.set(dynamic={"origin": str(seq.origin)})
    r = seq.run("--via-pr", env=install_git_fault(seq, "record"))
    assert r.returncode == 9 and "could not be recorded" in r.stderr, (r.stdout, r.stderr)
    assert "merged sm/task1 ->" not in r.stdout and seq.wt.exists()
    assert not (seq.prim / "audit/merge-ledger.jsonl").exists()
