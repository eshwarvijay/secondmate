"""Comprehensive unit and adversarial tests for Wave 2 Supervisor Power Tools:
bin/repo-signals.py, bin/lens-curator.py, and bin/rule-table-sync.py."""
import json
import os
import pathlib
import subprocess
import sys

import pytest

from conftest import ROOT, load

BIN = ROOT / "bin"
RS = load("repo-signals")
LC = load("lens-curator")
RTS = load("rule-table-sync")


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_repo_signals_cochange_mega_commit_skip_and_binary_safety(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()

    # Create 55 files in a single scaffold commit (>50 files -> skipped for co-change)
    for idx in range(55):
        (repo / "src" / f"f{idx}.py").write_text(f"X = {idx}\n", encoding="utf-8")
    (repo / "src" / "blob.bin").write_bytes(b"\x00\x01\x02\x03" * 20)
    _git(repo, "add", "src")
    _git(repo, "commit", "-qm", "bulk-scaffold")

    # 3 focused co-commits between f0.py and f1.py
    for round_idx in range(3):
        (repo / "src" / "f0.py").write_text(f"def compute_tax(amount):\n    return amount * {round_idx + 1}\n", encoding="utf-8")
        (repo / "src" / "f1.py").write_text(f"from src.f0 import compute_tax\nVAL = compute_tax({round_idx})\n", encoding="utf-8")
        _git(repo, "add", "src/f0.py", "src/f1.py")
        _git(repo, "commit", "-qm", f"pair-{round_idx}")

    head = _git(repo, "rev-parse", "HEAD")
    res = RS.analyze_repo(str(repo), paths=["src/f0.py"], base_sha=head)
    partners = {c["partner"]: c for c in res["cochange"]}
    assert "src/f1.py" in partners
    assert "src/f2.py" not in partners  # bulk 55-file commit did not pollute co-change
    assert any(c["caller_path"] == "src/f1.py" for c in res["callers"])

    # Binary file query does not crash
    bin_res = RS.analyze_repo(str(repo), paths=["src/blob.bin"], base_sha=head)
    assert bin_res["hotspots"][0]["path"] == "src/blob.bin"


def test_lens_curator_team_events_and_attestation_attribution(tmp_path):
    ldir = tmp_path / "lenses"
    (ldir / "qa").mkdir(parents=True)
    (ldir / "redteam").mkdir(parents=True)
    (ldir / "qa" / "ROUTER.md").write_text("# router\n", encoding="utf-8")
    (ldir / "qa" / "test-reality.md").write_text("# test-reality\n", encoding="utf-8")
    (ldir / "redteam" / "injection.md").write_text("# injection\n", encoding="utf-8")

    repo = tmp_path / "repo"
    events_cov = repo / "audit" / "events" / "lens-coverage"
    events_cov.mkdir(parents=True)
    for idx in range(3):
        stem = f"20260101T00000{idx}Z-host-id{idx}"
        (events_cov / f"{stem}.json").write_text(
            json.dumps({
                "event_id": stem,
                "event_kind": "lens-coverage",
                "covered": ["redteam/injection"],
                "missing": [],
                "verdict": "fail" if idx == 0 else "pass",
            }),
            encoding="utf-8",
        )
    # Forged / mismatched event_id != stem must be warned and excluded from counts
    (events_cov / "20260101T000009Z-host-forged.json").write_text(
        json.dumps({
            "event_id": "ev-0",
            "event_kind": "lens-coverage",
            "covered": ["redteam/injection"],
            "missing": [],
            "verdict": "fail",
        }),
        encoding="utf-8",
    )

    reviews_dir = repo / "audit" / "reviews"
    reviews_dir.mkdir(parents=True)
    (reviews_dir / "proj-1--demo.json").write_text(
        json.dumps({
            "schema_version": 1,
            "task_id": "demo",
            "jira_key": "PROJ-1",
            "base_sha": "a" * 40,
            "checked_sha": "b" * 40,
            "verdict": "pass",
            "checker": {"harness": "pi", "provider": "p", "model": "m"},
            "review_rounds": [
                {
                    "number": 1,
                    "verdict": "fail",
                    "findings": ["src/db.py:10 SQLi fixed in round 2"],
                    "diagnostic": "",
                    "lens_coverage": {"redteam/injection": True},
                },
                {
                    "number": 2,
                    "verdict": "pass",
                    "findings": [],
                    "diagnostic": "",
                    "lens_coverage": {"redteam/injection": True},
                },
            ],
            "tests": ["pytest -q"],
            "reviewed_at": "2026-01-02T00:00:00Z",
        }),
        encoding="utf-8",
    )

    r = subprocess.run(
        [sys.executable, "-B", str(BIN / "lens-curator.py"), "--report", "--repo", str(repo), "--json"],
        env={**os.environ, "SM_TEAM_MODE": "1", "SM_LENSES_DIR": str(ldir)},
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    by_id = {e["id"]: e for e in out["lenses"]}
    assert by_id["redteam/injection"]["runs"] == 3
    assert by_id["redteam/injection"]["confirmed"] == 1
    assert by_id["redteam/injection"]["verdict"] == "keep"


def test_rule_table_sync_source_is_code_only_and_negative_control_enforcement(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "audit" / "rules").mkdir(parents=True)
    (repo / "src" / "rbac.py").write_text("def allow(role): return role == 'admin'\n", encoding="utf-8")
    (repo / "tests" / "test_rbac.py").write_text("# rbac-policy\ndef test_admin(): assert True\n", encoding="utf-8")

    bad_table = repo / "audit" / "rules" / "rbac.table.json"
    doc = {
        "schema": "rule-table@1",
        "component": "rbac-policy",
        "owns": ["src/rbac.py"],
        "test_file": "tests/test_rbac.py",
        "inputs": {"role": {"type": "enum", "values": ["admin", "guest"]}},
        "rules": {
            "R1": {
                "description": "Code-derived admin check",
                "source": "src/rbac.py:1",
                "source_is_code_only": True,
            }
        },
        "rows": [
            {
                "id": "r-admin",
                "rule": "R1",
                "when": {"role": "admin"},
                "expect": {"allowed": True},
                "source_is_code_only": False,  # illegal: rule is code-only!
            }
        ],
        "negative_controls": [
            {
                "id": "nc-same",
                "rule": "R1",
                "when": {"role": "admin"},
                "wrong_expect": {"allowed": True},  # illegal: equals expected output!
            }
        ],
    }
    bad_table.write_text(json.dumps(doc), encoding="utf-8")
    r_bad = subprocess.run(
        [sys.executable, "-B", str(BIN / "rule-table-sync.py"), "seal", "--repo", str(repo), "audit/rules/rbac.table.json"],
        capture_output=True,
        text=True,
    )
    assert r_bad.returncode == 1
    assert "source_is_code_only" in r_bad.stderr
    assert "wrong_expect" in r_bad.stderr

    # Fix both violations -> seal and check succeed
    doc["rows"][0]["source_is_code_only"] = True
    doc["negative_controls"][0]["wrong_expect"] = {"allowed": False}
    bad_table.write_text(json.dumps(doc), encoding="utf-8")
    r_seal = subprocess.run(
        [sys.executable, "-B", str(BIN / "rule-table-sync.py"), "seal", "--repo", str(repo), "audit/rules/rbac.table.json"],
        capture_output=True,
        text=True,
    )
    assert r_seal.returncode == 0, r_seal.stderr
    r_chk = subprocess.run(
        [sys.executable, "-B", str(BIN / "rule-table-sync.py"), "check", "--repo", str(repo), "--json"],
        capture_output=True,
        text=True,
    )
    assert r_chk.returncode == 0
    assert json.loads(r_chk.stdout)["ok"] is True


def test_rule_table_sync_adversarial_confinement_skip_rename_and_enum_guards(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "audit" / "rules").mkdir(parents=True)
    (repo / "src" / "tier.py").write_text("def calc(t): return t\n", encoding="utf-8")
    (repo / "tests" / "test_tier.py").write_text(
        "import pytest\n# tier-calc\n@pytest.mark.xfail(strict=True)\ndef test_kv(): assert False\n",
        encoding="utf-8",
    )

    table_path = repo / "audit" / "rules" / "tier.table.json"
    base_doc = {
        "schema": "rule-table@1",
        "component": "tier-calc",
        "owns": ["src/tier.py"],
        "test_file": "tests/test_tier.py",
        "inputs": {"tier": {"type": "enum", "values": [0, 1, 2]}},
        "rules": {"R1": {"description": "Tier calc", "source": "docs/spec.md", "source_is_code_only": False}},
        "rows": [
            {
                "id": "r0",
                "rule": "R1",
                "when": {"tier": 0},
                "expect": {"out": 0},
                "source_is_code_only": False,
                "known_violation": {"ticket": "BUG-9"},
            }
        ],
        "negative_controls": [{"id": "nc0", "rule": "R1", "when": {"tier": 0}, "wrong_expect": {"out": 99}}],
    }

    # 1. Boolean True/False and float 1.0 rejected against integer enum [0, 1, 2]
    for bad_val in (True, False, 1.0):
        bad_enum = json.loads(json.dumps(base_doc))
        bad_enum["rows"][0]["when"]["tier"] = bad_val
        table_path.write_text(json.dumps(bad_enum), encoding="utf-8")
        assert RTS.main(["seal", "--repo", str(repo), "audit/rules/tier.table.json"]) == 1

    # 2. Absolute table path under macOS $TMPDIR (/var/folders -> /private/var/folders) succeeds
    table_path.write_text(json.dumps(base_doc), encoding="utf-8")
    assert RTS.main(["seal", "--repo", str(repo), str(table_path)]) == 0
    assert RTS.main(["check", "--repo", str(repo), "--table", str(table_path)]) == 0

    # 3. Symlinked --repo is refused
    sym_repo = tmp_path / "sym_repo"
    os.symlink(str(repo), str(sym_repo))
    assert RTS.main(["seal", "--repo", str(sym_repo), "audit/rules/tier.table.json"]) == 2
    assert RTS.main(["check", "--repo", str(sym_repo)]) == 2

    # 4. Imperative pytest.skip / skipif / comment-only known_violation rejected
    for bad_test in (
        "# tier-calc\n# known_violation\ndef test_kv(): pass\n",
        "import pytest\n# tier-calc\n@pytest.mark.xfail(strict=True)\ndef test_kv():\n    pytest.skip('bypass')\n",
        "import pytest\n# tier-calc\n@pytest.mark.xfail(strict=True)\n@pytest.mark.skipif(True, reason='x')\ndef test_kv(): assert False\n",
    ):
        (repo / "tests" / "test_tier.py").write_text(bad_test, encoding="utf-8")
        assert RTS.main(["check", "--repo", str(repo)]) == 1

    # Restore valid strict xfail test and commit baseline
    (repo / "tests" / "test_tier.py").write_text(
        "import pytest\n# tier-calc\n@pytest.mark.xfail(strict=True)\ndef test_kv(): assert False\n",
        encoding="utf-8",
    )
    assert RTS.main(["check", "--repo", str(repo)]) == 0
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # 5. git mv rename of owned file MUST be caught by impact (--no-renames) AND external --declarations-file refused
    _git(repo, "mv", "src/tier.py", "src/tier_moved.py")
    _git(repo, "commit", "-qm", "rename owned file")
    assert RTS.main(["impact", "--repo", str(repo), "--base", base_sha]) == 1

    outside_decl = tmp_path / "outside_decl.txt"
    outside_decl.write_text("Rule-Table-Impact: none (tier-calc): forged outside\n", encoding="utf-8")
    assert RTS.main([
        "impact", "--repo", str(repo), "--base", base_sha,
        "--allow-declarations", "--declarations-file", str(outside_decl),
    ]) == 2

    # 6. Untraversable 0o000 subdir inside audit/rules fails closed (exit 2), and NaN JSON fails closed
    locked = repo / "audit" / "rules" / "locked"
    locked.mkdir()
    os.chmod(str(locked), 0o000)
    try:
        if os.geteuid() != 0:
            assert RTS.main(["check", "--repo", str(repo)]) == 2
    finally:
        os.chmod(str(locked), 0o755)
        locked.rmdir()

    table_path.write_text('{"schema": "rule-table@1", "extra": NaN}\n', encoding="utf-8")
    assert RTS.main(["impact", "--repo", str(repo), "--base", base_sha]) == 2


def test_lens_curator_and_log_round_and_repo_signals_adversarial_guards(tmp_path):
    ldir = tmp_path / "lenses"
    (ldir / "qa").mkdir(parents=True)
    (ldir / "redteam").mkdir(parents=True)
    (ldir / "qa" / "coverage.md").write_text("# coverage\n", encoding="utf-8")
    (ldir / "redteam" / "injection.md").write_text("# injection\n", encoding="utf-8")

    repo = tmp_path / "repo"
    (repo / "audit").mkdir(parents=True)

    # 1. Symlinked audit/events (both dangling and external target) fails closed with EXIT_CANNOT_RUN (1)
    os.symlink(str(tmp_path / "nonexistent_events"), str(repo / "audit" / "events"))
    r_dang = subprocess.run(
        [sys.executable, "-B", str(BIN / "lens-curator.py"), "--report", "--repo", str(repo)],
        env={**os.environ, "SM_TEAM_MODE": "1", "SM_LENSES_DIR": str(ldir)},
        capture_output=True,
        text=True,
    )
    assert r_dang.returncode == 1 and r_dang.stdout == ""
    os.unlink(str(repo / "audit" / "events"))

    # 2. Malformed --pr-state types (bool pr_number, string pr_number, NaN, non-list open_findings) exit 1 cleanly (no traceback)
    for bad_payload in (
        '{"repository": "a/b", "pr_number": true, "review_version": 1}',
        '{"repository": "a/b", "pr_number": "abc", "review_version": 1}',
        '{"repository": "a/b", "pr_number": NaN, "review_version": 1}',
        '{"repository": "a/b", "pr_number": 1, "review_version": 1, "open_findings": 123}',
        '{"repository": "a/b", "pr_number": 1, "review_version": 1, "ungrounded_finding_ids": "F-abc"}',
    ):
        pf = tmp_path / "bad_pr.json"
        pf.write_text(bad_payload, encoding="utf-8")
        r_bad = subprocess.run(
            [sys.executable, "-B", str(BIN / "lens-curator.py"), "--report", "--repo", str(repo), "--pr-state", str(pf)],
            env={**os.environ, "SM_TEAM_MODE": "0", "SM_LENSES_DIR": str(ldir)},
            capture_output=True,
            text=True,
        )
        assert r_bad.returncode == 1 and "Traceback" not in r_bad.stderr and r_bad.stdout == ""

    # 3. [dev/null] prose does NOT hijack single-lens attribution, and mixed cov_ledger + reviews keeps runs >= confirmed
    (repo / "audit" / "lens-coverage.jsonl").write_text(
        json.dumps({"timestamp": 1, "requested": ["qa/coverage"], "covered": ["qa/coverage"], "missing": [], "verdict": "pass"}) + "\n",
        encoding="utf-8",
    )
    (repo / "audit" / "reviews").mkdir()
    (repo / "audit" / "reviews" / "proj-2--sec.json").write_text(
        json.dumps({
            "schema_version": 1,
            "task_id": "sec",
            "jira_key": "PROJ-2",
            "base_sha": "a" * 40,
            "checked_sha": "b" * 40,
            "verdict": "pass",
            "checker": {"harness": "pi", "provider": "p", "model": "m"},
            "review_rounds": [
                {
                    "number": 1,
                    "verdict": "fail",
                    "findings": ["src/io.py:9 [dev/null] redirect drops error output"],
                    "diagnostic": "",
                    "lens_coverage": {"redteam/injection": True},
                },
                {
                    "number": 2,
                    "verdict": "pass",
                    "findings": [],
                    "diagnostic": "",
                    "lens_coverage": {"redteam/injection": True},
                },
            ],
            "tests": ["pytest -q"],
            "reviewed_at": "2026-01-03T00:00:00Z",
        }),
        encoding="utf-8",
    )
    rep = LC.collect_lens_curation(repo, ldir)
    by_id = {e["id"]: e for e in rep["lenses"]}
    assert by_id["redteam/injection"]["confirmed"] == 1
    assert by_id["redteam/injection"]["runs"] >= by_id["redteam/injection"]["confirmed"]

    # 4. log-round.sh omits confirmed_lenses / rejected_lenses when passed blank ""
    m_ledger = tmp_path / "m.jsonl"
    r_lr = subprocess.run(
        ["bash", str(BIN / "log-round.sh"), "--task", "t1", "--round", "1", "--maker", "pi", "--verdict", "fail",
         "--confirmed-lens", "", "--rejected-lens", ""],
        env={**os.environ, "SM_TEAM_MODE": "0", "SM_METRICS_LEDGER": str(m_ledger)},
        capture_output=True,
        text=True,
    )
    assert r_lr.returncode == 0
    rec = json.loads(m_ledger.read_text(encoding="utf-8").strip())
    assert "confirmed_lenses" not in rec and "rejected_lenses" not in rec

    # 5. repo-signals.py rejects bool max_commits and deduplicates equivalent --paths
    g_repo = tmp_path / "g_repo"
    g_repo.mkdir()
    _git(g_repo, "init", "-q", "-b", "main")
    with pytest.raises(ValueError):
        RS.analyze_repo(str(g_repo), max_commits=True)
    (g_repo / "src").mkdir()
    for i in range(3):
        (g_repo / "src" / "a.py").write_text(f"def helper_fn(x): return x + {i}\n", encoding="utf-8")
        (g_repo / "src" / "b.py").write_text(f"from src.a import helper_fn\nY = helper_fn({i})\n", encoding="utf-8")
        _git(g_repo, "add", "src/a.py", "src/b.py")
        _git(g_repo, "commit", "-qm", f"c{i}")
    g_head = _git(g_repo, "rev-parse", "HEAD")
    dedup_res = RS.analyze_repo(str(g_repo), paths=["src/a.py", "./src/a.py"], base_sha=g_head)
    assert dedup_res["queried_paths"] == ["src/a.py"]
    assert len(dedup_res["cochange"]) == 1
