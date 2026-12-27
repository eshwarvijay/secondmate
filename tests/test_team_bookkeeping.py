"""Team-mode (SM_TEAM_MODE=1) bookkeeping: real CLIs, real git clones, real merges."""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
LESSON = "workflow/commit-before-done"
EV = "audit/events"


def sh(args, cwd, env=None, inp=None, check=False):
    r = subprocess.run([str(a) for a in args], cwd=str(cwd), env=env, input=inp, capture_output=True, text=True)
    if check:
        assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r


def py(script, args, cwd, env, inp=None):
    return sh([sys.executable, BIN / script, *args], cwd, env, inp)


def git(cwd, *args, check=True):
    return sh(["git", *args], cwd, check=check)


def team_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SM_")}
    env.update(SM_TEAM_MODE="1")
    env.update(extra)
    return env


def legacy_env(**extra):
    env = team_env(**extra)
    del env["SM_TEAM_MODE"]
    return env


def events(cwd, kind):
    d = pathlib.Path(cwd) / EV / kind
    return sorted(d.glob("*.json")) if d.is_dir() else []


def make_base(tmp_path):
    base = tmp_path / "base"
    (base / "audit" / "flow").mkdir(parents=True)
    (base / "lessons" / "workflow").mkdir(parents=True)
    shutil.copy(ROOT / "bin/lessons" / (LESSON + ".md"), base / "lessons/workflow/commit-before-done.md")
    (base / "audit/INDEX.md").write_text("# index\n")
    (base / "audit/flow/.keep").write_text("")
    (base / ".gitignore").write_text(".secondmate/\ndecisions.jsonl\ndecisions.jsonl.lock\ninj.jsonl\n*.lock\n")
    git(base, "init", "-q", "-b", "main")
    git(base, "config", "user.email", "t@t")
    git(base, "config", "user.name", "t")
    git(base, "add", "-A")
    git(base, "commit", "-q", "-m", "base")
    git(base, "config", "receive.denyCurrentBranch", "ignore")
    return base


def clone(base, tmp_path, name):
    d = tmp_path / name
    git(tmp_path, "clone", "-q", str(base), str(d))
    git(d, "config", "user.email", f"{name}@t")
    git(d, "config", "user.name", name)
    return d


# ---------------------------------------------------------------- mode strictness
@pytest.mark.parametrize("val", ["true", "yes", "2", "01", " 1"])
def test_invalid_mode_refused_by_every_writer(tmp_path, val):
    env = team_env(SM_TEAM_MODE=val, SM_LESSONS_DIR=str(ROOT / "bin/lessons"))
    assert py("team-events.py", ["mode"], tmp_path, env).returncode == 2
    r = sh([BIN / "log-round.sh", "--task", "t", "--round", "1", "--maker", "pi", "--verdict", "pass"], tmp_path, env)
    assert r.returncode == 2
    assert py("hold.py", ["open"], tmp_path, env).returncode != 0
    assert py("audit-log.py", ["reindex"], tmp_path, dict(env, SM_AUDIT_DIR=str(tmp_path / "a"))).returncode != 0
    r = py("lesson-lookup.py", ["tag", "--lesson-id", LESSON, "--outcome", "helpful"], tmp_path, env)
    assert r.returncode == 2
    assert not (tmp_path / "audit").exists() and not (tmp_path / "decisions.jsonl").exists()


# ---------------------------------------------------------------- holds
def hold_and_token(cwd, env):
    r = py("hold.py", ["hold", "--task", "t1", "--q", "merge?", "--sha", "abc123"], cwd, env)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.split()
    return lines[0], lines[-1]


def check(cwd, env, hid, sha="abc123"):
    return py("hold.py", ["check-merge", "--id", hid, "--sha", sha, "--task", "t1"], cwd, env)


def test_hold_events_and_legacy_history_mixed(tmp_path):
    cwd = tmp_path
    lenv = legacy_env()
    old_id, old_tok = hold_and_token(cwd, lenv)
    open_id, open_tok = hold_and_token(cwd, lenv)
    assert py("hold.py", ["answer", old_id, "--token", old_tok, "--a", "yes", "--sha", "abc123"], cwd, lenv).returncode == 0
    legacy_bytes = (cwd / "decisions.jsonl").read_bytes()

    env = team_env()
    new_id, _new_tok = hold_and_token(cwd, env)
    assert (cwd / "decisions.jsonl").read_bytes() == legacy_bytes, "team mode must not append to the legacy aggregate"
    assert len(events(cwd, "hold")) == 1
    opened = py("hold.py", ["open"], cwd, env).stdout
    assert open_id in opened and new_id in opened and old_id not in opened
    # answering a legacy hold from team mode writes an EVENT; token and sha binding still enforced
    r = py("hold.py", ["answer", open_id, "--token", open_tok, "--a", "yes", "--sha", "WRONG"], cwd, env)
    assert r.returncode != 0 and len(events(cwd, "hold")) == 1
    assert py("hold.py", ["answer", open_id, "--token", "bad", "--a", "yes", "--sha", "abc123"], cwd, env).returncode != 0
    assert py("hold.py", ["answer", open_id, "--token", open_tok, "--a", "yes", "--sha", "abc123"], cwd, env).returncode == 0
    assert (cwd / "decisions.jsonl").read_bytes() == legacy_bytes
    assert len(events(cwd, "hold")) == 2
    assert py("hold.py", ["answer", open_id, "--token", open_tok, "--a", "no", "--sha", "abc123"], cwd, env).returncode != 0
    for hid in (old_id, open_id):
        assert check(cwd, env, hid).returncode == 0
        assert check(cwd, env, hid, "other").returncode != 0
    assert check(cwd, env, new_id).returncode != 0  # unanswered


def test_hold_fails_closed_on_corrupt_or_conflicting_history(tmp_path):
    env = team_env()
    hid, tok = hold_and_token(tmp_path, env)
    assert py("hold.py", ["answer", hid, "--token", tok, "--a", "yes", "--sha", "abc123"], tmp_path, env).returncode == 0
    assert check(tmp_path, env, hid).returncode == 0
    answer_ev = [p for p in events(tmp_path, "hold") if json.loads(p.read_text())["ev"] == "answer"][0]
    d = answer_ev.parent

    # a second, DIFFERENT answer (as another clone would produce) -> every command refuses
    other = json.loads(answer_ev.read_text())
    other["a"] = "no"
    other["event_id"] = "29990101T000000Z-other-" + "0" * 32
    (d / (other["event_id"] + ".json")).write_text(json.dumps(other))
    for args in (["open"], ["check-merge", "--id", hid, "--sha", "abc123", "--task", "t1"]):
        r = py("hold.py", args, tmp_path, env)
        assert r.returncode != 0 and "conflicting" in (r.stderr + r.stdout), args
    (d / (other["event_id"] + ".json")).unlink()

    # an IDENTICAL duplicate answer is not a conflict
    same = json.loads(answer_ev.read_text())
    same["event_id"] = "29990101T000000Z-same-" + "0" * 32
    (d / (same["event_id"] + ".json")).write_text(json.dumps(same))
    assert check(tmp_path, env, hid).returncode == 0
    (d / (same["event_id"] + ".json")).unlink()

    # corrupt / misnamed / symlinked / unreadable event files: refuse, never accept the approval
    bad = d / "29990101T000000Z-bad-corrupt.json"
    for content in ("{nope", "[]", json.dumps({"event_id": "x", "event_kind": "hold"})):
        bad.write_text(content)
        r = check(tmp_path, env, hid)
        assert r.returncode != 0 and "fail closed" in r.stderr, content
    bad.unlink()
    bad.symlink_to(answer_ev)
    assert check(tmp_path, env, hid).returncode != 0
    bad.unlink()
    if os.geteuid() != 0:
        answer_ev.chmod(0)
        try:
            assert check(tmp_path, env, hid).returncode != 0
        finally:
            answer_ev.chmod(0o644)
    assert check(tmp_path, env, hid).returncode == 0  # restored history approves again

    # a malformed legacy line also blocks check-merge (no skip into an older approval)
    (tmp_path / "decisions.jsonl").write_text("{torn\n")
    r = check(tmp_path, env, hid)
    assert r.returncode != 0 and "malformed" in r.stderr


def test_hold_event_write_failure_does_not_fall_back(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "audit").symlink_to(tmp_path / "elsewhere")
    r = py("hold.py", ["hold", "--task", "t", "--q", "q"], tmp_path, team_env())
    assert r.returncode != 0 and "no legacy fallback" in r.stderr
    assert not (tmp_path / "decisions.jsonl").exists() and list((tmp_path / "elsewhere").iterdir()) == []


# ---------------------------------------------------------------- metrics / lens coverage
def test_metrics_and_lens_coverage_events(tmp_path):
    env = team_env()
    for i in range(3):
        r = sh([BIN / "log-round.sh", "--task", f"t{i}", "--round", "1", "--maker", "pi", "--verdict", "pass"], tmp_path, env)
        assert r.returncode == 0 and ".json" in r.stderr and r.stdout == ""
    recs = [json.loads(p.read_text()) for p in events(tmp_path, "metrics")]
    assert sorted(r["task"] for r in recs) == ["t0", "t1", "t2"] and len({r["event_id"] for r in recs}) == 3
    assert not (tmp_path / "audit/metrics.jsonl").exists()

    envelope = '```json\n{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"a/x":true}}\n```\n'
    py("verdict.py", ["--lenses", "a/x,b/y"], tmp_path, env, inp=envelope)  # verdict may degrade; the record is the point
    lens = [json.loads(p.read_text()) for p in events(tmp_path, "lens-coverage")]
    assert len(lens) == 1 and lens[0]["missing"] == ["b/y"] and lens[0]["covered"] == ["a/x"]
    assert not (tmp_path / "audit/lens-coverage.jsonl").exists()


# ---------------------------------------------------------------- lessons
def lesson_env(base):
    return team_env(SM_LESSONS_DIR=str(base / "lessons"), SM_LESSON_LEDGER=str(base / "inj.jsonl"))


def tag(cwd, env, outcome="helpful", task="task-1", evidence="commit abcdef1 fixed it", lid=LESSON):
    return py("lesson-lookup.py", ["tag", "--lesson-id", lid, "--outcome", outcome, "--task-id", task,
                                   "--evidence", evidence], cwd, env)


def curator_row(cwd, env):
    r = py("lesson-curator.py", ["--report"], cwd, env)
    assert r.returncode == 0, r.stderr
    return next(l for l in r.stdout.splitlines() if LESSON in l)


def test_lesson_tag_events_aggregate_with_legacy_baseline(tmp_path):
    base = make_base(tmp_path)
    env = lesson_env(base)
    md = base / "lessons/workflow/commit-before-done.md"
    before = md.read_bytes()
    assert "helpful_count: 7" in md.read_text()

    assert tag(base, env, task="").returncode == 2
    assert tag(base, env, evidence="").returncode == 2
    assert tag(base, env, evidence="ok").returncode == 2
    assert tag(base, env, lid="no/such").returncode != 0
    assert events(base, "lesson-feedback") == []

    assert tag(base, env, "helpful", "task-1").returncode == 0
    assert tag(base, env, "helpful", "task-2").returncode == 0
    assert tag(base, env, "harmful", "task-3").returncode == 0
    assert md.read_bytes() == before, "team-mode tag must not mutate lesson markdown"
    assert len(events(base, "lesson-feedback")) == 3

    out = py("lesson-lookup.py", ["--task", "commit before done"], base, env).stdout
    assert "(helpful 9/10)" in out, out  # 7 baseline + 2 helpful events; 1 harmful
    row = curator_row(base, env)
    assert re.search(r"\b9\b", row) and re.search(r"\b1\b", row), row

    # a copied event (other filename) is not a second vote; a corrupt one is ignored
    src = events(base, "lesson-feedback")[0]
    (src.parent / "20990101T000000Z-copy-x.json").write_text(src.read_text())
    (src.parent / "20990101T000001Z-bad-x.json").write_text("{nope")
    assert "(helpful 9/10)" in py("lesson-lookup.py", ["--task", "commit before done"], base, env).stdout
    assert curator_row(base, env) == row
    assert md.read_bytes() == before


def test_legacy_tag_unchanged_without_team_mode(tmp_path):
    base = make_base(tmp_path)
    env = legacy_env(SM_LESSONS_DIR=str(base / "lessons"), SM_LESSON_LEDGER=str(base / "inj.jsonl"))
    r = py("lesson-lookup.py", ["tag", "--lesson-id", LESSON, "--outcome", "helpful"], base, env)
    assert r.returncode == 0 and "helpful_count: 8" in (base / "lessons/workflow/commit-before-done.md").read_text()
    assert events(base, "lesson-feedback") == []


def test_lesson_proposal_requires_evidence_and_installs_nothing(tmp_path):
    base = make_base(tmp_path)
    env = lesson_env(base)
    args = ["propose", "--task-id", "task-9", "--evidence", "audit/flow/2026-x--task-9.md#L10",
            "--title", "T", "--text", "Do X."]
    assert py("lesson-lookup.py", args, base, legacy_env(SM_LESSONS_DIR=str(base / "lessons"))).returncode == 2
    assert py("lesson-lookup.py", ["propose", "--task-id", "task-9", "--title", "T", "--text", "x"], base, env).returncode == 2
    assert py("lesson-lookup.py", args, base, env).returncode == 0
    ev = json.loads(events(base, "lesson-proposal")[0].read_text())
    assert ev["task_id"] == "task-9" and ev["status"] == "proposed" and ev["text"] == "Do X."
    assert sorted(p.name for p in (base / "lessons/workflow").iterdir()) == ["commit-before-done.md"]
    r = py("team-events.py", ["read", "--kind", "lesson-proposal"], base, env)
    assert r.returncode == 0 and len(r.stdout.splitlines()) == 1


# ---------------------------------------------------------------- audit index
def test_audit_index_goes_to_local_view_only(tmp_path):
    base = make_base(tmp_path)
    env = team_env()
    index_before = (base / "audit/INDEX.md").read_bytes()
    r = py("audit-log.py", ["add", "--type", "flow", "--task", "tt", "--date", "2026-01-01", "--title", "hello"],
           base, env, inp="b\n")
    assert r.returncode == 0, r.stderr
    assert (base / "audit/INDEX.md").read_bytes() == index_before
    assert "hello" in (base / ".secondmate/team-view/INDEX.md").read_text()
    assert git(base, "status", "--porcelain", "--", ".secondmate").stdout == ""  # ignored
    assert py("audit-log.py", ["list", "--type", "flow"], base, env).returncode == 0


# ---------------------------------------------------------------- ledger-lock commit tooling
def test_ledger_lock_commits_events_and_refuses_rewrites(tmp_path):
    base = make_base(tmp_path)
    env = team_env()
    sh([BIN / "log-round.sh", "--task", "t", "--round", "1", "--maker", "pi", "--verdict", "pass"], base, env, check=True)
    r = py("ledger-lock.py", ["commit", "--repo", base, "--message", "events"], base, env)
    assert r.returncode == 0, r.stdout + r.stderr
    ev = events(base, "metrics")[0]
    assert git(base, "ls-files", str(ev.relative_to(base))).stdout.strip()
    ev.write_text(ev.read_text().replace('"t"', '"tampered"'))
    assert py("ledger-lock.py", ["dirt", "--repo", base], base, env).returncode == 1


# ---------------------------------------------------------------- 10 independent clones
def test_ten_clones_produce_and_merge_without_conflicts_or_double_count(tmp_path):
    base = make_base(tmp_path)
    holds = []
    for i in range(10):
        c = clone(base, tmp_path, f"c{i}")
        env = team_env(SM_LESSONS_DIR=str(c / "lessons"), SM_LESSON_LEDGER=str(c / "inj.jsonl"))
        sh([BIN / "log-round.sh", "--task", f"task-{i}", "--round", "1", "--maker", "pi", "--verdict", "pass"],
           c, env, check=True)
        assert tag(c, env, "helpful", f"task-{i}", f"commit {i}abcdef evidence").returncode == 0
        r = py("audit-log.py", ["add", "--type", "flow", "--task", f"task-{i}", "--date", "2026-02-01",
                                "--title", f"t{i}"], c, env, inp="b\n")
        assert r.returncode == 0, r.stderr
        hid, tok = hold_and_token(c, env)
        holds.append(hid)
        assert py("hold.py", ["answer", hid, "--token", tok, "--a", "yes", "--sha", "abc123"], c, env).returncode == 0
        r = py("ledger-lock.py", ["commit", "--repo", c, "--message", f"audit: clone {i}"], c, env)
        assert r.returncode == 0, r.stdout + r.stderr
        assert git(c, "status", "--porcelain").stdout.strip() == "", git(c, "status", "--porcelain").stdout
        git(c, "push", "-q", "origin", f"HEAD:refs/heads/clone-{i}")

    # merge all ten into one integration clone: zero conflicts; tracked INDEX and lesson counter untouched
    m = clone(base, tmp_path, "merged")
    for i in range(10):
        git(m, "fetch", "-q", "origin", f"clone-{i}")
        r = git(m, "merge", "--no-edit", "FETCH_HEAD", check=False)
        assert r.returncode == 0, f"merge of clone {i} conflicted:\n{r.stdout}{r.stderr}"
    assert (m / "audit/INDEX.md").read_bytes() == (base / "audit/INDEX.md").read_bytes()
    assert "helpful_count: 7" in (m / "lessons/workflow/commit-before-done.md").read_text()
    for kind, n in (("metrics", 10), ("lesson-feedback", 10), ("hold", 20)):
        evs = events(m, kind)
        assert len(evs) == n, (kind, len(evs))
        ids = [json.loads(p.read_text())["event_id"] for p in evs]
        assert len(set(ids)) == n and all(len(x.split("-")[-1]) == 32 for x in ids)
    tasks = sorted(json.loads(p.read_text())["task"] for p in events(m, "metrics"))
    assert tasks == sorted(f"task-{i}" for i in range(10))
    evid = sorted(json.loads(p.read_text())["evidence"] for p in events(m, "lesson-feedback"))
    assert evid == sorted(f"commit {i}abcdef evidence" for i in range(10))

    env = team_env(SM_LESSONS_DIR=str(m / "lessons"), SM_LESSON_LEDGER=str(m / "inj.jsonl"))
    # counted exactly once each: 7 baseline + 10 events
    assert "(helpful 17/17)" in py("lesson-lookup.py", ["--task", "commit before done"], m, env).stdout
    assert re.search(r"\b17\b", curator_row(m, env))
    for hid in holds:  # every approval made in its own clone authorizes the merge in the integrated checkout
        assert check(m, env, hid).returncode == 0
        assert check(m, env, hid, "def456").returncode != 0
    assert py("hold.py", ["open"], m, env).stdout.strip() == ""
    assert len(list((m / "audit/flow").glob("2026-02-01--task-*.md"))) == 10
    r = py("team-events.py", ["read", "--kind", "metrics"], m, env)
    assert r.returncode == 0 and len(r.stdout.splitlines()) == 10
