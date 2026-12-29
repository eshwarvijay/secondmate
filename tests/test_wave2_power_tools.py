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
        (events_cov / f"20260101T00000{idx}Z-host-id{idx}.json").write_text(
            json.dumps({
                "event_id": f"ev-{idx}",
                "event_kind": "lens-coverage",
                "covered": ["redteam/injection"],
                "missing": [],
                "verdict": "fail" if idx == 0 else "pass",
            }),
            encoding="utf-8",
        )
    # Duplicate event_id must be deduped
    (events_cov / "20260101T000009Z-host-dup.json").write_text(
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
