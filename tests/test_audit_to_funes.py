"""Tests for bin/audit-to-funes.py: determinism, real corpus, fail-closed safety, and funes --check."""
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys

import pytest
from conftest import ROOT, run

FUNES_BIN = shutil.which("funes") or (
    str(pathlib.Path.home() / ".local" / "bin" / "funes")
    if (pathlib.Path.home() / ".local" / "bin" / "funes").is_file()
    else None
)


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Dev", "-c", "user.email=dev@example.com", *args],
        check=True,
        capture_output=True,
    )


def _seed_repo(repo, remote="https://github.com/acme/widget.git"):
    _git(repo, "init", "-q")
    if remote:
        _git(repo, "remote", "add", "origin", remote)
    (repo / "audit" / "decision").mkdir(parents=True)
    (repo / "audit" / "flow").mkdir(parents=True)
    (repo / "audit" / "reviews").mkdir(parents=True)
    for k in ("hold", "metrics", "merge", "lens-coverage", "lesson-proposal", "lesson-feedback"):
        (repo / "audit" / "events" / k).mkdir(parents=True)

    (repo / "audit" / "decision" / "2026-11-05--use-gcs.md").write_text(
        "## 2026-11-05 — Use GCS per repo\n\n- **Decisions:** Store per-repo Lance indexes in GCS.\n",
        encoding="utf-8",
    )
    (repo / "audit" / "flow" / "2026-11-05--use-gcs.md").write_text(
        "## 2026-11-05 — Use GCS per repo\n\n- **Outcome:** merged\n",
        encoding="utf-8",
    )
    (repo / "audit" / "reviews" / "PROJ-42--use-gcs.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "task_id": "use-gcs:v1",  # contains ':' — converter must sanitize out of IDs
                "jira_key": "PROJ-42",
                "base_sha": "1" * 40,
                "checked_sha": "2" * 40,
                "checker": {"harness": "agy", "provider": "google", "model": "gemini-4-argon-high"},
                "review_rounds": [
                    {"number": 1, "verdict": "fail", "findings": ["src/gcs.rs:12 missing probe"], "lens_coverage": {"qa/coverage": True}},
                    {"number": 2, "verdict": "pass", "findings": [], "lens_coverage": {"qa/coverage": True}},
                ],
                "verdict": "pass",
                "tests": ["cargo test"],
                "audit": {
                    "flow": "audit/flow/2026-11-05--use-gcs.md",
                    "decision": "audit/decision/2026-11-05--use-gcs.md",
                },
                "reviewed_at": "2026-11-05T18:45:00+05:30",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    events = {
        "hold": {"event_id": "20261105T130000Z-box-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "event_kind": "hold", "ev": "hold", "ts": "2026-11-05T18:30:00", "task": "use-gcs", "q": "approve?"},
        "metrics": {"event_id": "20261105T130100Z-box-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "event_kind": "metrics", "ts": "2026-11-05T18:31:00", "task": "use-gcs", "verdict": "pass"},
        "merge": {"event_id": "20261105T130200Z-box-cccccccccccccccccccccccccccccccc", "event_kind": "merge", "ts": "2026-11-05T18:32:00", "task": "use-gcs"},
        "lens-coverage": {"event_id": "20261105T130300Z-box-dddddddddddddddddddddddddddddddd", "event_kind": "lens-coverage", "timestamp": 1793883780.25},
        "lesson-proposal": {"event_id": "20261105T130400Z-box-eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee", "event_kind": "lesson-proposal", "task_id": "use-gcs", "title": "Check first_publish"},
        "lesson-feedback": {"event_id": "20261105T130500Z-box-ffffffffffffffffffffffffffffffff", "event_kind": "lesson-feedback", "lesson_id": "l1", "outcome": "helpful"},
    }
    for kind, rec in events.items():
        (repo / "audit" / "events" / kind / f"{rec['event_id']}.json").write_text(
            json.dumps(rec) + "\n", encoding="utf-8"
        )
    # Also plant legacy files to prove they are untouched and excluded by default.
    (repo / "decisions.jsonl").write_text('{"ev":"hold","id":"legacy1","ts":"2026-01-01T00:00:00"}\n', encoding="utf-8")
    (repo / "audit" / "metrics.jsonl").write_text('{"task":"old"}\n', encoding="utf-8")
    _git(repo, "add", "audit")
    _git(repo, "commit", "-qm", "add audit")


def test_selfcheck_is_hermetic_against_ambient_invalid_modes():
    env = {**os.environ, "SM_TEAM_MODE": "bogus", "SM_FUNES_MEMORY": "bogus", "PYTHONDONTWRITEBYTECODE": "1"}
    r = run("audit-to-funes.py", "selfcheck", env=env)
    assert r.returncode == 0 and "selfcheck OK" in r.stdout, (r.stdout, r.stderr)


def test_cross_clone_determinism_across_paths_and_timezones(tmp_path):
    r1 = tmp_path / "alice" / "repo"
    r2 = tmp_path / "bob" / "repo"
    r1.mkdir(parents=True)
    _seed_repo(r1)
    subprocess.run(["git", "clone", "-q", str(r1), str(r2)], check=True)
    _git(r2, "remote", "set-url", "origin", "git@github.com:ACME/Widget.git")
    # Adding a second remote (`upstream`) on Bob's clone must NOT change session_id hashes!
    _git(r2, "remote", "add", "upstream", "https://github.com/upstream-org/widget.git")

    o1, o2 = tmp_path / "o1", tmp_path / "o2"
    e1 = {**os.environ, "TZ": "America/Los_Angeles", "PYTHONDONTWRITEBYTECODE": "1"}
    e2 = {**os.environ, "TZ": "Asia/Kolkata", "PYTHONDONTWRITEBYTECODE": "1"}
    p1 = run("audit-to-funes.py", "--repo", r1, "--out", o1, "--json", env=e1)
    p2 = run("audit-to-funes.py", "--repo", r2, "--out", o2, "--json", env=e2)
    assert p1.returncode == 0 and p2.returncode == 0, (p1.stderr, p2.stderr)

    f1 = sorted(x.name for x in o1.glob("*.funes.jsonl"))
    f2 = sorted(x.name for x in o2.glob("*.funes.jsonl"))
    assert f1 == f2 and len(f1) == 9

    for name in f1:
        t1 = [json.loads(l) for l in (o1 / name).read_text(encoding="utf-8").splitlines()]
        t2 = [json.loads(l) for l in (o2 / name).read_text(encoding="utf-8").splitlines()]
        assert len(t1) == len(t2)
        for a, b in zip(t1, t2):
            # Identity, timestamps, roles, seq, and text must match across clones/timezones (only cwd differs).
            for k in ("format", "session_id", "turn_uuid", "seq", "ts", "role", "harness", "blocks"):
                assert a[k] == b[k], (name, k, a[k], b[k])
            assert a["cwd"] == str(r1.resolve()) and b["cwd"] == str(r2.resolve())
            assert a["ts"].endswith("Z")
            assert a["role"] != "user"
            assert ":" not in a["session_id"] and ":" not in a["turn_uuid"]
            # Output files are 0600.
            assert stat.S_IMODE((o1 / name).stat().st_mode) == 0o600

    # Verify review timestamp normalized +05:30 -> UTC Z (18:45+05:30 == 13:15Z) and audit.flow/decision preserved.
    rev = [json.loads(l) for l in next(o1.glob("*review*.funes.jsonl")).read_text(encoding="utf-8").splitlines()]
    assert len(rev) == 3 and rev[0]["ts"] == "2026-11-05T13:15:00Z" and [x["seq"] for x in rev] == [0, 1, 2]
    assert rev[1]["parent_uuid"] == rev[0]["turn_uuid"]
    rev_text = rev[0]["blocks"][0]["text"]
    assert "Flow: audit/flow/2026-11-05--use-gcs.md" in rev_text
    assert "Decision: audit/decision/2026-11-05--use-gcs.md" in rev_text


def test_linked_worktree_resolves_primary_checkout_cwd(tmp_path):
    primary = tmp_path / "primary"
    primary.mkdir()
    _seed_repo(primary)
    wt = tmp_path / "linked-wt"
    _git(primary, "worktree", "add", "-q", "-b", "feat/x", str(wt))

    out = tmp_path / "out"
    r = run("audit-to-funes.py", "--repo", wt, "--out", out, "--json")
    assert r.returncode == 0, r.stderr
    summary = json.loads(r.stdout)
    assert summary["cwd"] == str(primary.resolve())


def test_real_secondmate_audit_corpus_converts_cleanly_and_passes_funes_check(tmp_path):
    out = tmp_path / "sm-audit-out"
    r = run("audit-to-funes.py", "--repo", ROOT, "--out", out, "--json")
    assert r.returncode == 0, r.stderr
    s = json.loads(r.stdout)
    assert s["counts"]["decision"] >= 60 and s["counts"]["flow"] >= 60
    assert s["files"] == s["counts"]["decision"] + s["counts"]["flow"] + s["counts"]["review"] + s["counts"]["event"]

    if FUNES_BIN:
        chk = subprocess.run([FUNES_BIN, "index", "--check", str(out)], capture_output=True, text=True)
        assert chk.returncode == 0, (chk.stdout, chk.stderr)
        assert "rejected" not in chk.stderr.lower()


def test_fail_closed_on_corrupt_symlink_fifo_bad_date_and_invalid_env(tmp_path):
    # Invalid SM_FUNES_MEMORY refuses before creating out dir.
    repo = tmp_path / "r"
    repo.mkdir()
    _seed_repo(repo)
    out = tmp_path / "out"
    r = run("audit-to-funes.py", "--repo", repo, "--out", out, env={**os.environ, "SM_FUNES_MEMORY": "yes"})
    assert r.returncode == 1 and "SM_FUNES_MEMORY" in r.stderr and not out.exists()

    # Invalid calendar date (2026-02-31) fails closed with zero files written.
    (repo / "audit" / "decision" / "2026-02-31--bad.md").write_text("## 2026-02-31 — Bad\n\nbody\n", encoding="utf-8")
    r = run("audit-to-funes.py", "--repo", repo, "--out", out, "--source", "worktree")
    assert r.returncode == 1 and "invalid calendar date" in r.stderr and not out.exists()
    (repo / "audit" / "decision" / "2026-02-31--bad.md").unlink()

    # FIFO fails closed without hanging.
    fifo = repo / "audit" / "flow" / "2026-11-06--hang.md"
    os.mkfifo(str(fifo))
    r = run("audit-to-funes.py", "--repo", repo, "--out", out, "--source", "worktree")
    assert r.returncode == 1 and "non-regular" in r.stderr and not out.exists()
    fifo.unlink()

    # Corrupt event_id != stem fails closed.
    bad_ev = repo / "audit" / "events" / "hold" / "20261105T139900Z-box-11111111111111111111111111111111.json"
    bad_ev.write_text(json.dumps({"event_id": "wrong", "event_kind": "hold"}) + "\n", encoding="utf-8")
    r = run("audit-to-funes.py", "--repo", repo, "--out", out, "--source", "worktree")
    assert r.returncode == 1 and "does not match filename stem" in r.stderr and not out.exists()
    bad_ev.unlink()

    # Refuses writing inside audit/ itself.
    r = run("audit-to-funes.py", "--repo", repo, "--out", repo / "audit" / "sub")
    assert r.returncode == 1 and "inside audit dir" in r.stderr

    # Refuses output dir containing foreign .jsonl files.
    out.mkdir()
    (out / "other.jsonl").write_text("{}\n", encoding="utf-8")
    r = run("audit-to-funes.py", "--repo", repo, "--out", out)
    assert r.returncode == 1 and "non-funes .jsonl" in r.stderr


def test_refuses_relative_out_symlink_relative_audit_symlink_secondmate_symlink_and_git_dir_symlink(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_repo(repo)
    outside = tmp_path / "outside"
    outside.mkdir()

    # 1. Relative --out symlink must be refused without writing to `outside`.
    os.symlink(str(outside), str(tmp_path / "rel_out_link"))
    r = run("audit-to-funes.py", "--repo", repo, "--out", "rel_out_link", cwd=tmp_path)
    assert r.returncode == 1 and "symlink" in r.stderr and list(outside.iterdir()) == []

    # 2. Symlinked `<repo>/.secondmate` ancestor under default output dir must be refused.
    os.symlink(str(outside), str(repo / ".secondmate"))
    r = run("audit-to-funes.py", "--repo", repo)
    assert r.returncode == 1 and "symlink" in r.stderr and list(outside.iterdir()) == []
    (repo / ".secondmate").unlink()

    # 3. Relative --audit-dir symlink in worktree mode must be refused.
    os.symlink(str(repo / "audit"), str(tmp_path / "rel_audit_link"))
    r = run("audit-to-funes.py", "--repo", repo, "--audit-dir", "rel_audit_link", "--out", tmp_path / "ok_out", "--source", "worktree", cwd=tmp_path)
    assert r.returncode == 1 and "symlink" in r.stderr and not (tmp_path / "ok_out").exists()

    # 4. Parent-traversing relative `../symlink/child` and `nonexistent/../symlink/child`
    # (relative and absolute) for --out and --audit-dir must fail closed.
    sub_cwd = tmp_path / "sub_cwd"
    sub_cwd.mkdir()
    r = run("audit-to-funes.py", "--repo", repo, "--out", "../rel_out_link/child", cwd=sub_cwd)
    assert r.returncode == 1 and "symlink" in r.stderr and list(outside.iterdir()) == []
    r = run("audit-to-funes.py", "--repo", repo, "--out", "nonexistent/../rel_out_link/child", cwd=tmp_path)
    assert r.returncode == 1 and "symlink" in r.stderr and list(outside.iterdir()) == []
    r = run("audit-to-funes.py", "--repo", repo, "--out", f"{tmp_path}/nonexistent/../rel_out_link/child2")
    assert r.returncode == 1 and "symlink" in r.stderr and list(outside.iterdir()) == []
    r = run(
        "audit-to-funes.py",
        "--repo",
        repo,
        "--audit-dir",
        "../rel_audit_link/decision",
        "--out",
        tmp_path / "ok_out2",
        "--source",
        "worktree",
        cwd=sub_cwd,
    )
    assert r.returncode == 1 and "symlink" in r.stderr and not (tmp_path / "ok_out2").exists()
    r = run(
        "audit-to-funes.py",
        "--repo",
        repo,
        "--audit-dir",
        "nonexistent/../rel_audit_link/decision",
        "--out",
        tmp_path / "ok_out3",
        "--source",
        "worktree",
        cwd=tmp_path,
    )
    assert r.returncode == 1 and "symlink" in r.stderr and not (tmp_path / "ok_out3").exists()

    # 5. Committed directory symlink `audit/decision -> /etc` (mode 120000) in git mode must fail closed.
    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    _git(repo2, "init", "-q")
    (repo2 / "audit").mkdir()
    os.symlink("/etc", str(repo2 / "audit" / "decision"))
    _git(repo2, "add", "audit/decision")
    _git(repo2, "commit", "-qm", "dir symlink")
    r = run("audit-to-funes.py", "--repo", repo2, "--out", tmp_path / "out2", "--source", "git")
    assert r.returncode == 1 and "non-regular git object" in r.stderr and not (tmp_path / "out2").exists()


def test_seeded_output_passes_real_funes_index_check(tmp_path):
    if not FUNES_BIN:
        pytest.skip("funes binary not installed")
    repo = tmp_path / "r"
    repo.mkdir()
    _seed_repo(repo)
    out = tmp_path / "out"
    r = run("audit-to-funes.py", "--repo", repo, "--out", out)
    assert r.returncode == 0, r.stderr
    chk = subprocess.run([FUNES_BIN, "index", "--check", str(out)], capture_output=True, text=True)
    assert chk.returncode == 0, (chk.stdout, chk.stderr)
