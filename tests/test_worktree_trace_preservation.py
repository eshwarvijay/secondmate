"""Tests for Gap 3 Phase 1: worktree trace preservation, URL spoofing defenses, early fail-closed
SM_FUNES_MEMORY validation, close-out teardown ordering & non-wedging warnings, multi-harness
sync-memory.sh + Sync & Attribution Receipt, and doctor.sh agent/workspace diagnostics.
"""
import importlib.util
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import Dict, List, Optional

import pytest
from conftest import ROOT

sys.dont_write_bytecode = True

BIN = ROOT / "bin"
REAL_GIT = shutil.which("git") or "/usr/bin/git"
FUNES_BIN = shutil.which("funes") or (
    str(pathlib.Path.home() / ".local" / "bin" / "funes")
    if (pathlib.Path.home() / ".local" / "bin" / "funes").is_file()
    else None
)


def _load_bin_module(filename: str, mod_name: str):
    path = BIN / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_exec(path: pathlib.Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _git(repo: pathlib.Path, *args: str) -> str:
    p = subprocess.run(
        [REAL_GIT, "-C", str(repo), "-c", "user.name=Dev", "-c", "user.email=dev@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return p.stdout.strip()


def _setup_primary_and_worktree(tmp_path: pathlib.Path, name: str = "task1"):
    origin = tmp_path / "origin.git"
    subprocess.run([REAL_GIT, "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    primary = tmp_path / "primary"
    subprocess.run([REAL_GIT, "clone", "-q", str(origin), str(primary)], check=True)
    _git(primary, "checkout", "-q", "-b", "main")
    (primary / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(primary, "add", "app.py")
    _git(primary, "commit", "-qm", "initial")
    _git(primary, "push", "-q", "origin", "main")

    branch = f"sm/{name}"
    _git(primary, "checkout", "-q", "-b", branch)
    (primary / f"{name}.txt").write_text("feature\n", encoding="utf-8")
    _git(primary, "add", f"{name}.txt")
    _git(primary, "commit", "-qm", f"add {name}")
    _git(primary, "checkout", "-q", "main")
    _git(primary, "merge", "-q", "--ff-only", branch)
    _git(primary, "push", "-q", "origin", "main")

    wt = tmp_path / f"wt-{name}"
    _git(primary, "worktree", "add", "-q", str(wt), branch)
    return origin, primary, wt, branch


def test_remote_url_normalization_rejects_query_fragment_userinfo_and_traversal(tmp_path):
    audit_mod = _load_bin_module("audit-to-funes.py", "sm_audit_mod")
    norm = audit_mod._normalize_remote_identity

    valid = {
        "git@github.com:acme/widget.git": "acme/widget",
        "https://github.com/acme/widget.git/": "acme/widget",
        "ssh://git@github.com:22/acme/widget-1.0.git": "acme/widget-1.0",
        "https://oauth2:tok_abc@gitlab.com/group/sub/repo.git": "sub/repo",
        "https://huggingface.co/datasets/acme/kb": "acme/kb",
    }
    for url, expected in valid.items():
        assert norm(url) == expected, url

    adversarial = [
        "ext::/acme/trusted",
        "git@evil.com:foo:/acme/trusted.git",
        "ssh://-oProxyCommand=evil/acme/trusted.git",
        "-oProxyCommand=evil:acme/trusted.git",
        "https://evil.com/a%2fb/acme/trusted.git",
        "https://attacker.example/x#/acme/trusted.git",
        "https://attacker.example/x?next=/acme/trusted.git",
        "git@attacker.example:x#/acme/trusted.git",
        "git@attacker.example:x?q=/acme/trusted.git",
        "https://user@evil.example@github.com/acme/trusted.git",
        "https://@github.com/acme/trusted.git",
        "git@evil@github.com:acme/trusted.git",
        "@github.com:acme/trusted.git",
        "https://github.com/evil/../acme/trusted.git",
        "https://github.com/./trusted.git",
        "https://github.com/acme/..",
        "https://github.com/acme/.",
        "https://github.com/foo@bar/trusted.git",
        "file:///tmp/acme/trusted.git",
        "https:///acme/trusted.git",
        "https://github.com/acme/trusted\nspoof/repo",
        "https://github.com/acme/trusted\x00/repo",
        "https://github.com/acme/trusted repo",
        "https://github.com/acme/trusted\\repo",
        "local/path:acme/trusted",
    ]
    for bad in adversarial:
        assert norm(bad) is None, f"audit-to-funes accepted spoofed URL: {bad!r}"

    # Verify init-repo-funes.sh enforces identical rejection on git origin URLs.
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", "https://github.com/acme/demo.git")
    fhome = tmp_path / "fhome"
    fhome.mkdir()
    subprocess.run(
        ["bash", str(BIN / "init-repo-funes.sh"), "--repo", str(repo), "--remote", "gs://team-bucket/demo"],
        env={**os.environ, "FUNES_HOME": str(fhome), "PYTHONDONTWRITEBYTECODE": "1"},
        check=True,
        capture_output=True,
    )
    for bad in adversarial:
        if any(c in bad for c in ("\x00", "\n")):
            continue
        _git(repo, "config", "remote.origin.url", bad)
        chk = subprocess.run(
            ["bash", str(BIN / "init-repo-funes.sh"), "--repo", str(repo), "--check"],
            env={**os.environ, "FUNES_HOME": str(fhome), "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            check=True,
        )
        assert chk.stdout.strip() == "NO_ORIGIN:gs://team-bucket/demo", (bad, chk.stdout)


@pytest.mark.parametrize("bad_mode", ["yes", "true", "2", " 1", "enabled"])
def test_invalid_sm_funes_memory_exits_2_before_any_git_call(tmp_path, bad_mode):
    poison_bin = tmp_path / "poison_bin"
    poison_bin.mkdir()
    git_marker = tmp_path / "git_was_called"
    _write_exec(poison_bin / "git", f"#!/bin/sh\necho \"$@\" >> '{git_marker}'\nexit 99\n")

    base_env = {
        **os.environ,
        "PATH": f"{poison_bin}:/usr/bin:/bin",
        "SM_FUNES_MEMORY": bad_mode,
        "SM_TEAM_MODE": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    cmds = [
        ["bash", str(BIN / "close-out.sh"), "--repo", str(tmp_path), "--task-id", "t1", "--owner", "o", "--token", "x"],
        [sys.executable, "-B", str(BIN / "close-out-evidence.py"), "--repo", str(tmp_path), "--task-id", "t1", "--owner", "o", "--token", "x", "--backend", "git"],
        ["bash", str(BIN / "mark-maker.sh"), "--cwd", str(tmp_path)],
        [sys.executable, "-B", str(BIN / "preserve-worktree-traces.py"), "--repo", str(tmp_path), "--worktree", str(tmp_path)],
    ]
    for argv in cmds:
        p = subprocess.run(argv, env=base_env, capture_output=True, text=True)
        assert p.returncode == 2, (argv, p.returncode, p.stdout, p.stderr)
        assert "SM_FUNES_MEMORY" in p.stderr, (argv, p.stderr)
        assert not git_marker.exists(), f"{argv[1]} invoked git before validating SM_FUNES_MEMORY!"

    # Also verify preserve-worktree-traces.py exits 0 with zero git calls when SM_FUNES_MEMORY is unset or 0.
    for off_val in ("", "0"):
        env_off = {**base_env, "SM_FUNES_MEMORY": off_val}
        p_off = subprocess.run(
            [sys.executable, "-B", str(BIN / "preserve-worktree-traces.py"), "--repo", str(tmp_path), "--worktree", str(tmp_path)],
            env=env_off,
            capture_output=True,
            text=True,
        )
        assert p_off.returncode == 0 and not git_marker.exists()


def test_preserve_worktree_traces_all_harnesses_spool_mtime_and_funes_check(tmp_path):
    _, primary, wt, _ = _setup_primary_and_worktree(tmp_path, "feat")
    wt_sib = tmp_path / "wt-feat-2"
    _git(primary, "worktree", "add", "-q", "-b", "sm/feat-2", str(wt_sib), "main")

    primary_real = os.path.realpath(str(primary))
    wt_real = os.path.realpath(str(wt))
    wt_sib_real = os.path.realpath(str(wt_sib))

    # Symlink escape inside worktree: transcript claiming cwd=<wt>/escape_link must NOT be attributed to primary!
    outside_repo = tmp_path / "outside-secret-repo"
    outside_repo.mkdir()
    os.symlink(str(outside_repo), str(wt / "escape_link"))

    # 1. Claude transcripts (main + subagent + journal.jsonl + sibling + escape)
    cdir = tmp_path / "claude"
    munged = re.sub(r"[^A-Za-z0-9]", "-", wt_real)
    pdir_c = cdir / "projects" / munged
    (pdir_c / "c-main" / "subagents").mkdir(parents=True)
    (pdir_c / "c-main.jsonl").write_text(
        json.dumps({"type": "user", "cwd": f"{wt_real}/deleted/subdir", "uuid": "cu1", "timestamp": "2026-12-10T08:00:00Z", "message": {"role": "user", "content": "implement feature"}}) + "\n"
        + json.dumps({"type": "assistant", "cwd": f"{wt_real}/deleted/subdir", "uuid": "cu2", "parentUuid": "cu1", "timestamp": "2026-12-10T08:00:02Z", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "checking"}, {"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "pytest"}}]}}) + "\n"
        + json.dumps({"type": "user", "cwd": f"{wt_real}/deleted/subdir", "uuid": "cu3", "parentUuid": "cu2", "timestamp": "2026-12-10T08:00:04Z", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "all green"}]}}) + "\n",
        encoding="utf-8",
    )
    (pdir_c / "c-main" / "subagents" / "agent-sub1.jsonl").write_text(
        json.dumps({"type": "user", "cwd": wt_real, "uuid": "su1", "timestamp": "2026-12-10T08:01:00Z", "message": {"role": "user", "content": "subagent check"}}) + "\n",
        encoding="utf-8",
    )
    (pdir_c / "c-main" / "subagents" / "journal.jsonl").write_text(
        json.dumps({"cwd": wt_real, "note": "ignored journal"}) + "\n",
        encoding="utf-8",
    )
    (pdir_c / "c-escaped.jsonl").write_text(
        json.dumps({"type": "user", "cwd": str(wt / "escape_link"), "uuid": "eu1", "timestamp": "2026-12-10T08:02:00Z", "message": {"role": "user", "content": "escaped"}}) + "\n",
        encoding="utf-8",
    )
    munged_sib = re.sub(r"[^A-Za-z0-9]", "-", wt_sib_real)
    (cdir / "projects" / munged_sib).mkdir(parents=True)
    (cdir / "projects" / munged_sib / "c-sibling.jsonl").write_text(
        json.dumps({"type": "user", "cwd": wt_sib_real, "uuid": "sib1", "timestamp": "2026-12-10T08:03:00Z", "message": {"role": "user", "content": "sibling"}}) + "\n",
        encoding="utf-8",
    )

    # 2. Pi transcript
    pdir = tmp_path / "pi"
    (pdir / "agent" / "sessions" / "--wt-feat--").mkdir(parents=True)
    (pdir / "agent" / "sessions" / "--wt-feat--" / "2026-12-10_pi1.jsonl").write_text(
        json.dumps({"type": "session", "id": "header-id", "cwd": wt_real}) + "\n"
        + json.dumps({"type": "message", "id": "pm1", "timestamp": 1796889600000, "message": {"role": "user", "content": [{"type": "text", "text": "review diff"}]}}) + "\n"
        + json.dumps({"type": "message", "id": "pm2", "parentId": "pm1", "timestamp": "2026-12-10T08:05:00+05:30", "message": {"role": "assistant", "content": [{"type": "text", "text": "looks clean"}]}}) + "\n",
        encoding="utf-8",
    )

    # 3. Agy transcript (+ adversarial sid names in cwds/)
    gdir = tmp_path / "gemini"
    cwds = gdir / "antigravity-cli" / "plugin_data" / "funes" / "cwds"
    cwds.mkdir(parents=True)
    (cwds / "agy-good-1").write_text(f"{wt_real}/src\n", encoding="utf-8")
    (cwds / "bad:colon").write_text(f"{wt_real}\n", encoding="utf-8")
    os.symlink("/etc/hosts", str(cwds / "symlink-sid"))
    alog = gdir / "antigravity-ide" / "brain" / "agy-good-1" / ".system_generated" / "logs"
    alog.mkdir(parents=True)
    (alog / "transcript_full.jsonl").write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-10T08:10:00Z", "content": "<USER_REQUEST>\nbuild widget\n</USER_REQUEST>"}) + "\n"
        + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-10T08:10:02Z", "content": "working", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "make test"}}]}) + "\n"
        + json.dumps({"step_index": 2, "type": "GENERIC", "created_at": "2026-12-10T08:10:05Z", "content": "PASS"}) + "\n"
        + json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-10T08:10:06Z", "content": "retried step index"}) + "\n",
        encoding="utf-8",
    )

    # 4. Pending spool files (matching wt, sibling wt, and symlinked spool file)
    fhome = tmp_path / "fhome"
    for h in ("claude", "pi", "agy"):
        (fhome / "spool" / h).mkdir(parents=True)
    sp_match = fhome / "spool" / "agy" / "pending-wt.funes.jsonl"
    sp_match.write_text(
        json.dumps({"format": 1, "session_id": "sp-wt", "cwd": wt_real, "turn_uuid": "t1", "seq": 0, "ts": "2026-12-10T08:12:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "in wt"}], "harness": "agy"}) + "\n",
        encoding="utf-8",
    )
    orig_mtime = 1712345678
    os.utime(str(sp_match), (orig_mtime, orig_mtime))

    sp_sib = fhome / "spool" / "pi" / "pending-sib.funes.jsonl"
    sib_body = json.dumps({"format": 1, "session_id": "sp-sib", "cwd": wt_sib_real, "turn_uuid": "t1", "seq": 0, "ts": "2026-12-10T08:12:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "in sib"}], "harness": "pi"}) + "\n"
    sp_sib.write_text(sib_body, encoding="utf-8")

    outside_spool_target = tmp_path / "outside-spool.funes.jsonl"
    outside_spool_body = json.dumps({"format": 1, "session_id": "sp-sym", "cwd": wt_real, "turn_uuid": "t1", "seq": 0, "ts": "2026-12-10T08:12:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "sym"}], "harness": "claude"}) + "\n"
    outside_spool_target.write_text(outside_spool_body, encoding="utf-8")
    os.symlink(str(outside_spool_target), str(fhome / "spool" / "claude" / "sym.funes.jsonl"))

    # Remove escape_link before running or keep it: keeping it proves live symlink escape inside wt is rejected!
    t0 = time.monotonic()
    r = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BIN / "preserve-worktree-traces.py"),
            "--repo",
            str(primary),
            "--worktree",
            str(wt),
            "--funes-home",
            str(fhome),
            "--claude-dir",
            str(cdir),
            "--pi-dir",
            str(pdir),
            "--gemini-dir",
            str(gdir),
            "--json",
        ],
        env={**os.environ, "SM_FUNES_MEMORY": "1", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert r.returncode == 0, (r.stdout, r.stderr)
    # Subprocess startup + preservation stays well within budget.
    assert elapsed_ms < 500, f"unexpectedly slow: {elapsed_ms:.1f}ms"

    summary = json.loads(r.stdout)
    assert summary["preserved_files"] == 4
    assert summary["by_harness"] == {"claude": 2, "pi": 1, "agy": 1}
    assert summary["rewritten_spools"] == 1
    assert any("non-regular spool entry" in w for w in summary["warnings"])

    out_dir = pathlib.Path(summary["out_dir"])
    assert out_dir.name == "secondmate-funes-traces"
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o700
    # Zero non-.funes.jsonl files or temp leftovers in out_dir or spools.
    for d in (out_dir, fhome / "spool" / "claude", fhome / "spool" / "pi", fhome / "spool" / "agy"):
        for ent in d.iterdir():
            if not ent.is_symlink():
                assert ent.name.endswith(".funes.jsonl"), f"stray file in {d}: {ent.name}"

    names = sorted(p.name for p in out_dir.glob("*.funes.jsonl"))
    assert names == [
        "agy-agy-good-1.funes.jsonl",
        "claude-agent-sub1.funes.jsonl",
        "claude-c-main.funes.jsonl",
        "pi-2026-12-10_pi1.funes.jsonl",
    ]
    for f in out_dir.glob("*.funes.jsonl"):
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
        for line in f.read_text(encoding="utf-8").splitlines():
            turn = json.loads(line)
            assert turn["cwd"] == primary_real
            assert turn["ts"].endswith("Z")

    # Verify Claude tool_result resolved tool_name="Bash" and Agy duplicate step_index got -2 suffix.
    claude_turns = [json.loads(l) for l in (out_dir / "claude-c-main.funes.jsonl").read_text(encoding="utf-8").splitlines()]
    assert claude_turns[2]["role"] == "tool" and claude_turns[2]["blocks"][0]["tool_name"] == "Bash"
    agy_turns = [json.loads(l) for l in (out_dir / "agy-agy-good-1.funes.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [t["turn_uuid"] for t in agy_turns] == ["agy-good-1-0", "agy-good-1-1", "agy-good-1-2", "agy-good-1-2-2"]
    assert agy_turns[2]["blocks"][0]["tool_name"] == "run_command"

    # Verify spool rewrite preserved exact mtime, left sibling spool untouched, and never followed symlink!
    assert json.loads(sp_match.read_text(encoding="utf-8").splitlines()[0])["cwd"] == primary_real
    assert int(sp_match.stat().st_mtime) == orig_mtime
    assert sp_sib.read_text(encoding="utf-8") == sib_body
    assert outside_spool_target.read_text(encoding="utf-8") == outside_spool_body

    # Validate generated turns against real `funes index --check` if available.
    if FUNES_BIN:
        chk = subprocess.run([FUNES_BIN, "index", "--check", str(out_dir)], capture_output=True, text=True)
        assert chk.returncode == 0, (chk.stdout, chk.stderr)
        assert "rejected" not in chk.stderr.lower()


def test_preserve_refuses_primary_unrelated_repo_and_symlink_paths(tmp_path):
    _, primary, wt, _ = _setup_primary_and_worktree(tmp_path, "sec")
    other_repo = tmp_path / "other"
    other_repo.mkdir()
    _git(other_repo, "init", "-q", "-b", "main")
    (other_repo / "f").write_text("1\n", encoding="utf-8")
    _git(other_repo, "add", "f")
    _git(other_repo, "commit", "-qm", "init")
    other_wt = tmp_path / "other-wt"
    _git(other_repo, "worktree", "add", "-q", "-b", "feat/o", str(other_wt), "main")

    wt_link = tmp_path / "wt-symlink"
    os.symlink(str(wt), str(wt_link))
    out_target = tmp_path / "outside-out"
    out_target.mkdir()
    out_link = tmp_path / "out-symlink"
    os.symlink(str(out_target), str(out_link))

    env = {**os.environ, "SM_FUNES_MEMORY": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    for bad_args in [
        ["--repo", str(primary), "--worktree", str(primary)],
        ["--repo", str(wt), "--worktree", str(wt)],
        ["--repo", str(primary), "--worktree", str(other_wt)],
        ["--repo", str(primary), "--worktree", str(wt_link)],
        ["--repo", str(primary), "--worktree", str(wt), "--out-dir", str(out_link)],
    ]:
        p = subprocess.run(
            [sys.executable, "-B", str(BIN / "preserve-worktree-traces.py"), *bad_args],
            env=env,
            capture_output=True,
            text=True,
        )
        assert p.returncode == 1, (bad_args, p.returncode, p.stdout, p.stderr)
    assert list(out_target.iterdir()) == []


@pytest.mark.parametrize("team_mode", ["0", "1"])
def test_close_out_preserves_only_after_preconditions_and_warns_without_wedging(tmp_path, team_mode):
    _, primary, wt, branch = _setup_primary_and_worktree(tmp_path, "co1")
    wt_real = os.path.realpath(str(wt))
    primary_real = os.path.realpath(str(primary))

    mock_bin = tmp_path / "mockbin"
    mock_bin.mkdir()
    _write_exec(mock_bin / "herdr", '#!/bin/sh\necho \'{"id":"m","result":{"workspaces":[],"panes":[]}}\'\n')

    fhome = tmp_path / "fhome"
    (fhome / "spool" / "agy").mkdir(parents=True)
    sp = fhome / "spool" / "agy" / "s1.funes.jsonl"
    sp.write_text(
        json.dumps({"format": 1, "session_id": "s1", "cwd": wt_real, "turn_uuid": "t1", "seq": 0, "ts": "2026-12-10T09:00:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "msg"}], "harness": "agy"}) + "\n",
        encoding="utf-8",
    )

    ledger_path = tmp_path / "claims.jsonl"
    base_env = {
        **os.environ,
        "PATH": f"{mock_bin}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "empty_home"),
        "FUNES_HOME": str(fhome),
        "SM_CLAIM_LEDGER": str(ledger_path),
        "SM_TEAM_MODE": team_mode,
        "SM_FUNES_MEMORY": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    (tmp_path / "empty_home").mkdir()

    claim_out = subprocess.run(
        [sys.executable, "-B", str(BIN / "claim-ledger.py"), "claim", "--task-id", "co1", "--owner", "o"],
        cwd=primary,
        env=base_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    tok = re.search(r"token=(\w+)", claim_out).group(1)

    extra = ["--backend", "git"] if team_mode == "1" else []

    # 1. Dirty worktree -> Phase 1 refuses BEFORE running preserve-worktree-traces.py (spool stays wt_real!).
    (wt / "dirty.tmp").write_text("wip\n", encoding="utf-8")
    p_dirty = subprocess.run(
        ["bash", str(BIN / "close-out.sh"), "--repo", str(primary), "--task-id", "co1", "--owner", "o", "--token", tok, "--base", "origin/main", *extra],
        env=base_env,
        capture_output=True,
        text=True,
    )
    assert p_dirty.returncode == 1
    assert json.loads(sp.read_text(encoding="utf-8").splitlines()[0])["cwd"] == wt_real
    (wt / "dirty.tmp").unlink()

    # 2. Clean & merged -> preserves spool cwd -> primary_real BEFORE removing wt!
    p_ok = subprocess.run(
        ["bash", str(BIN / "close-out.sh"), "--repo", str(primary), "--task-id", "co1", "--owner", "o", "--token", tok, "--base", "origin/main", *extra],
        env=base_env,
        capture_output=True,
        text=True,
    )
    assert p_ok.returncode == 0, (p_ok.stdout, p_ok.stderr)
    assert not wt.exists()
    assert json.loads(sp.read_text(encoding="utf-8").splitlines()[0])["cwd"] == primary_real

    # 3. Transient preservation error warns on stderr and NEVER blocks teardown or exits 3/4!
    _, primary2, wt2, _ = _setup_primary_and_worktree(tmp_path / "sub2", "co2")
    common2 = pathlib.Path(_git(primary2, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    bad_traces = common2 / "secondmate-funes-traces"
    bad_traces.mkdir(parents=True)
    # Plant a foreign non-.funes.jsonl file AND a Claude transcript so preserve-worktree-traces.py exits 1.
    (bad_traces / "poison.jsonl").write_text("{}\n", encoding="utf-8")
    wt2_real = os.path.realpath(str(wt2))
    cdir2 = tmp_path / "empty_home" / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", wt2_real)
    cdir2.mkdir(parents=True)
    (cdir2 / "s2.jsonl").write_text(
        json.dumps({"type": "user", "cwd": wt2_real, "uuid": "u1", "timestamp": "2026-12-10T09:05:00Z", "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    claim2 = subprocess.run(
        [sys.executable, "-B", str(BIN / "claim-ledger.py"), "claim", "--task-id", "co2", "--owner", "o"],
        cwd=primary2,
        env=base_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    tok2 = re.search(r"token=(\w+)", claim2).group(1)

    p_warn = subprocess.run(
        ["bash", str(BIN / "close-out.sh"), "--repo", str(primary2), "--task-id", "co2", "--owner", "o", "--token", tok2, "--base", "origin/main", *extra],
        env=base_env,
        capture_output=True,
        text=True,
    )
    assert p_warn.returncode == 0, (p_warn.stdout, p_warn.stderr)
    assert "WARNING: preserve-worktree-traces failed" in p_warn.stderr
    assert not wt2.exists()


def test_sync_memory_clean_tree_spools_retry_audit_only_receipt_and_secret_held(tmp_path):
    repo = tmp_path / "target-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "remote", "add", "origin", "https://github.com/acme/service-x.git")
    (repo / "audit" / "decision").mkdir(parents=True)
    (repo / "audit" / "decision" / "2026-12-15--arch.md").write_text(
        "## 2026-12-15 — Architecture choice\n\nBody.\n",
        encoding="utf-8",
    )
    # Intentionally NO .gitignore in target-repo! sync-memory.sh must leave working tree 100% clean.
    _git(repo, "add", "audit")
    _git(repo, "commit", "-qm", "seed audit")

    common_dir = pathlib.Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    traces_dir = common_dir / "secondmate-funes-traces"
    traces_dir.mkdir(parents=True)
    (traces_dir / "agy-wt1.funes.jsonl").write_text(
        json.dumps({"format": 1, "session_id": "wt1", "cwd": str(repo.resolve()), "turn_uuid": "t1", "seq": 0, "ts": "2026-12-15T10:00:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "wt trace"}], "harness": "agy"}) + "\n",
        encoding="utf-8",
    )

    fhome = tmp_path / "fhome"
    (fhome / "spool" / "claude").mkdir(parents=True)
    (fhome / "spool" / "agy").mkdir(parents=True)
    (fhome / "spool" / "claude" / "c1.funes.jsonl").write_text("{}\n", encoding="utf-8")
    (fhome / "spool" / "agy" / "a1.funes.jsonl").write_text("{}\n", encoding="utf-8")
    (fhome / "config.toml").write_text('[repo_remotes]\n"acme/service-x" = "gs://team-bucket/service-x"\n', encoding="utf-8")
    (repo / ".funes.toml").write_text('[memory]\nremote = "gs://team-bucket/service-x"\n', encoding="utf-8")
    _git(repo, "add", ".funes.toml")
    _git(repo, "commit", "-qm", "add funes toml")

    log_file = tmp_path / "funes.calls"
    busy_counter = tmp_path / "busy.count"
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    _write_exec(
        mock_bin / "funes",
        f"""#!/usr/bin/env bash
if [ "$1" = "config" ] && [ "$2" = "--help" ]; then
  echo "Usage: funes config <COMMAND>"
  exit 0
fi
echo "$*" >> "{log_file}"
if [ "$1" = "index" ] && [ "$2" = "--harness" ] && [ "$3" = "claude" ]; then
  n=0
  [ -f "{busy_counter}" ] && n=$(cat "{busy_counter}")
  n=$((n + 1))
  echo "$n" > "{busy_counter}"
  if [ "$n" -le 2 ]; then
    exit 75
  fi
  rm -f "{fhome}/spool/claude/c1.funes.jsonl"
  exit 0
fi
if [ "$1" = "status" ]; then
  printf 'memory: local\\nchunks: 10\\n4 chunks awaiting embedding\\n'
  exit 0
fi
if [ "$1" = "sessions" ]; then
  if printf '%s ' "$@" | grep -q -- '--memory local'; then
    printf '[2026-12-15T10:00:00Z → 2026-12-15T10:01:00Z] secondmate-audit acme/service-x 1 turns aud-1\\n'
    printf '[2026-12-15T10:02:00Z → 2026-12-15T10:03:00Z] claude_code acme/service-x 3 turns cl-1\\n'
    printf '[2026-12-15T10:04:00Z → 2026-12-15T10:05:00Z] agy acme/service-x 2 turns agy-1\\n'
    printf '[2026-12-15T10:06:00Z → 2026-12-15T10:07:00Z] agy -Users-dev-parent 2 turns agy-unattr-1\\n'
    printf '[2026-12-15T10:08:00Z → 2026-12-15T10:09:00Z] agy  1 turns agy-null-cwd\\n'
    printf -- '---\\n5 sessions\\n'
    exit 0
  fi
  if printf '%s ' "$@" | grep -q -- '--current-repo'; then
    printf '[2026-12-15T10:00:00Z → 2026-12-15T10:01:00Z] secondmate-audit acme/service-x 1 turns aud-1\\n'
    printf '[2026-12-15T10:02:00Z → 2026-12-15T10:03:00Z] claude acme/service-x 3 turns cl-1\\n'
    printf -- '---\\n2 sessions\\n'
    exit 0
  fi
fi
if [ "$1" = "push" ]; then
  if [ "${{MOCK_PUSH_HELD:-0}}" = "1" ]; then
    echo "gs://team-bucket/service-x: nothing published — held back 2 row(s) with secrets (AWS×2)"
    exit 2
  fi
  echo "gs://team-bucket/service-x: pushed 3 chunks"
  exit 0
fi
exit 0
""",
    )

    env = {
        **os.environ,
        "SM_FUNES_MEMORY": "1",
        "SM_SYNC_RETRY_DELAY": "0",
        "FUNES_HOME": str(fhome),
        "PATH": f"{mock_bin}:/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    # 1. Full sync: retries EX_TEMPFAIL=75 twice on claude spool, indexes audit + traces + spools, keeps git tree clean, prints receipt!
    r = subprocess.run(["bash", str(BIN / "sync-memory.sh"), "--repo", str(repo), "--yes"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert not (repo / ".secondmate").exists()

    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert sum(1 for c in calls if c == "index --harness claude --yes") == 3
    assert any(c.startswith("index ") and "secondmate-funes-audit --yes" in c for c in calls)
    assert any(c.startswith("index ") and "secondmate-funes-traces --yes" in c for c in calls)
    assert "index --harness agy --yes" in calls
    assert "push --current-repo --yes" in calls

    assert "Sync & Attribution Receipt (acme/service-x -> gs://team-bucket/service-x)" in r.stdout
    assert "secondmate-audit=1/1" in r.stdout
    assert "claude=1/1" in r.stdout
    assert "pi=0/0" in r.stdout
    assert "agy=1/0" in r.stdout
    # a1.funes.jsonl remained in spool/agy -> undrained_spool=1; status reported 4 unembedded; 2 local agy rows lacked repo!
    assert "undrained_spool=1" in r.stdout
    assert "unembedded=4" in r.stdout
    assert "unattributed_cwd=2" in r.stdout

    # 2. --audit-only skips draining harness spools.
    log_file.unlink()
    r_ao = subprocess.run(["bash", str(BIN / "sync-memory.sh"), "--repo", str(repo), "--audit-only", "--local-only", "--yes"], env=env, capture_output=True, text=True)
    assert r_ao.returncode == 0, (r_ao.stdout, r_ao.stderr)
    ao_calls = log_file.read_text(encoding="utf-8").splitlines()
    assert not any("--harness" in c for c in ao_calls), ao_calls

    # 3. Secret held (push exits 2): prints receipt with secret_held=1 warning AND exits 2.
    r_sec = subprocess.run(
        ["bash", str(BIN / "sync-memory.sh"), "--repo", str(repo), "--yes"],
        env={**env, "MOCK_PUSH_HELD": "1"},
        capture_output=True,
        text=True,
    )
    assert r_sec.returncode == 2, (r_sec.stdout, r_sec.stderr)
    assert "secret_held=1" in r_sec.stdout


def test_doctor_agent_integrations_and_multi_repo_parent_warning(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("git", "gh", "pi", "claude", "agy", "herdr", "trufflehog"):
        _write_exec(fake_bin / tool, f"#!/bin/sh\nif [ \"{tool}\" = \"git\" ]; then exec '{REAL_GIT}' \"$@\"; fi\nexit 0\n")
    _write_exec(fake_bin / "funes", '#!/bin/sh\nif [ "$1" = "config" ] && [ "$2" = "--help" ]; then exit 0; fi\nexit 0\n')

    fhome = tmp_path / "fhome"
    (fhome / "agents" / "claude").mkdir(parents=True)
    (fhome / "agents" / "claude" / "manifest.json").write_text('{"id":"claude"}\n', encoding="utf-8")
    (fhome / "spool" / "claude").mkdir(parents=True)
    # Symlinked manifest for pi must NOT count as OK!
    (fhome / "agents" / "pi").mkdir(parents=True)
    outside_manifest = tmp_path / "outside-manifest.json"
    outside_manifest.write_text('{"id":"pi"}\n', encoding="utf-8")
    os.symlink(str(outside_manifest), str(fhome / "agents" / "pi" / "manifest.json"))
    (fhome / "spool" / "pi").mkdir(parents=True)

    # Multi-repo parent directory containing a child git repo (`workspace/child-repo/.git`)
    workspace = tmp_path / "workspace"
    child_repo = workspace / "child-repo"
    child_repo.mkdir(parents=True)
    _git(child_repo, "init", "-q")

    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("SM_")}
    clean_env.update(
        PATH=f"{fake_bin}:/usr/bin:/bin",
        HOME=str(tmp_path / "home"),
        FUNES_HOME=str(fhome),
        SM_SECONDMATE_MARKETPLACE_DIR=str(tmp_path / "no-mkt"),
        SM_INSTALLED_PLUGINS_JSON=str(tmp_path / "no-inst.json"),
        SM_DOCTOR_LOCK_DIR=str(tmp_path / "lock"),
        SM_FUNES_INSTALL_DIR=str(fake_bin),
        PYTHONDONTWRITEBYTECODE="1",
    )
    (tmp_path / "home").mkdir()

    # 1. Legacy default (SM_FUNES_MEMORY unset) -> ZERO funes/integration/workspace rows!
    r_leg = subprocess.run(["bash", str(BIN / "doctor.sh"), "--json"], cwd=workspace, env=clean_env, capture_output=True, text=True)
    assert r_leg.returncode == 0, r_leg.stderr
    leg_names = [row["name"] for row in json.loads(r_leg.stdout)]
    assert not any("funes" in n.lower() for n in leg_names), leg_names

    # 2. Opted in (SM_FUNES_MEMORY=1) from multi-repo parent dir:
    env_on = {**clean_env, "SM_FUNES_MEMORY": "1"}
    r_on = subprocess.run(["bash", str(BIN / "doctor.sh"), "--json"], cwd=workspace, env=env_on, capture_output=True, text=True)
    assert r_on.returncode == 0, r_on.stderr
    rows = {row["name"]: row for row in json.loads(r_on.stdout)}

    assert rows["claude funes integration"]["status"] == "OK"
    assert rows["claude funes integration"]["category"] == "companion"
    assert rows["pi funes integration"]["status"] == "MISSING"
    assert rows["pi funes integration"]["fix"] == "funes add pi"
    assert rows["agy funes integration"]["status"] == "MISSING"
    assert rows["agy funes integration"]["fix"] == "funes add agy"

    ws_rows = [row for name, row in rows.items() if name.startswith("funes workspace cwd")]
    assert len(ws_rows) == 1
    assert ws_rows[0]["status"] == "MISSING"
    assert ws_rows[0]["category"] == "companion"
    assert "child-repo" in ws_rows[0]["fix"]

    # 3. doctor.sh --heal --yes skips the manual `cd` workspace warning cleanly without running `cd` as a fix.
    r_heal = subprocess.run(["bash", str(BIN / "doctor.sh"), "--heal", "--yes"], cwd=workspace, env=env_on, capture_output=True, text=True)
    assert "launch coding agents inside a child git repo" in r_heal.stdout


def test_pi_direct_munge_no_starvation_and_20kb_claude_attachment_cwd(tmp_path):
    _, primary, wt, _ = _setup_primary_and_worktree(tmp_path, "starve")
    primary_real = os.path.realpath(str(primary))
    wt_real = os.path.realpath(str(wt))

    # 1. Seed 1,050 unrelated older Pi session directories (exceeding MAX_FALLBACK_SCAN_FILES=1000)
    # plus a Pi worktree dir named with Pi's `--<core>--` munging convention AND a newer custom fallback dir.
    pdir = tmp_path / "pi"
    sessions_root = pdir / "agent" / "sessions"
    sessions_root.mkdir(parents=True)
    old_mtime = 1600000000
    for idx in range(1050):
        d = sessions_root / f"--aaa-old-{idx:04d}--"
        d.mkdir()
        jf = d / "old.jsonl"
        jf.write_text('{"type":"session","id":"o","cwd":"/nonexistent/old"}\n', encoding="utf-8")
        os.utime(str(d), (old_mtime, old_mtime))

    pi_core = re.sub(r"[/\\:]", "-", wt_real.lstrip("/\\"))
    direct_pi_dir = sessions_root / f"--{pi_core}--"
    direct_pi_dir.mkdir()
    (direct_pi_dir / "direct-pi.jsonl").write_text(
        json.dumps({"type": "session", "id": "s1", "cwd": wt_real}) + "\n"
        + json.dumps({"type": "message", "id": "m1", "timestamp": "2026-12-20T01:02:03.78Z", "message": {"role": "user", "content": [{"type": "text", "text": "direct pi hit"}]}}) + "\n",
        encoding="utf-8",
    )
    os.utime(str(direct_pi_dir), (old_mtime, old_mtime))

    recent_fallback_pi = sessions_root / "--zzz-recent-custom--"
    recent_fallback_pi.mkdir()
    (recent_fallback_pi / "recent-pi.jsonl").write_text(
        json.dumps({"type": "session", "id": "s2", "cwd": wt_real}) + "\n"
        + json.dumps({"type": "message", "id": "m2", "timestamp": "2026-12-20T01:02:03.123456789Z", "message": {"role": "user", "content": [{"type": "text", "text": "recent fallback pi hit"}]}}) + "\n",
        encoding="utf-8",
    )
    os.utime(str(recent_fallback_pi), (old_mtime + 50000, old_mtime + 50000))

    # 2. Seed a Claude fallback transcript whose first line is a >20 KiB `attachment` record carrying `cwd`!
    cdir = tmp_path / "claude"
    custom_c_bucket = cdir / "projects" / "unmunged-custom-bucket"
    custom_c_bucket.mkdir(parents=True)
    big_blob = "X" * (20 * 1024)
    (custom_c_bucket / "big-header.jsonl").write_text(
        json.dumps({
            "type": "attachment",
            "attachment": {"type": "file", "body": big_blob},
            "cwd": wt_real,
            "uuid": "att-0",
            "timestamp": "2026-12-20T02:00:00Z",
        }) + "\n"
        + json.dumps({
            "type": "user",
            "cwd": wt_real,
            "uuid": "cu-big-1",
            "timestamp": "2026-12-20T02:00:01.123456789Z",
            "message": {"role": "user", "content": "after 20kb attachment"},
        }) + "\n",
        encoding="utf-8",
    )

    fhome = tmp_path / "fhome"
    fhome.mkdir()
    r = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BIN / "preserve-worktree-traces.py"),
            "--repo",
            str(primary),
            "--worktree",
            str(wt),
            "--funes-home",
            str(fhome),
            "--claude-dir",
            str(cdir),
            "--pi-dir",
            str(pdir),
            "--gemini-dir",
            str(tmp_path / "no-gemini"),
            "--json",
        ],
        env={**os.environ, "SM_FUNES_MEMORY": "1", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, (r.stdout, r.stderr)
    summary = json.loads(r.stdout)
    assert summary["by_harness"] == {"claude": 1, "pi": 2, "agy": 0}, summary
    out_dir = pathlib.Path(summary["out_dir"])
    assert sorted(p.name for p in out_dir.glob("*.funes.jsonl")) == [
        "claude-big-header.funes.jsonl",
        "pi-direct-pi.funes.jsonl",
        "pi-recent-pi.funes.jsonl",
    ]
    t_78 = json.loads((out_dir / "pi-direct-pi.funes.jsonl").read_text(encoding="utf-8").split("\n")[0])
    t_ns = json.loads((out_dir / "pi-recent-pi.funes.jsonl").read_text(encoding="utf-8").split("\n")[0])
    assert t_78["ts"] == "2026-12-20T01:02:03.78Z" and t_78["cwd"] == primary_real
    assert t_ns["ts"] == "2026-12-20T01:02:03.123456789Z" and t_ns["cwd"] == primary_real
    if FUNES_BIN:
        chk = subprocess.run([FUNES_BIN, "index", "--check", str(out_dir)], capture_output=True, text=True)
        assert chk.returncode == 0, (chk.stdout, chk.stderr)


def test_rfc3339_strict_parser_unicode_line_separators_and_fhome_symlink_guard(tmp_path):
    pwt = _load_bin_module("preserve-worktree-traces.py", "sm_pwt_mod")

    # 1. Strict RFC 3339 parser handles 1-9 fractional digits & rejects compact/truncated ISO strings.
    fallback = "2026-01-01T00:00:00Z"
    assert pwt._normalize_rfc3339_utc("2026-12-01T10:02:00.123456789Z", fallback) == "2026-12-01T10:02:00.123456789Z"
    assert pwt._normalize_rfc3339_utc("2026-12-01 15:32:00.123456789+05:30", fallback) == "2026-12-01T10:02:00.123456789Z"
    assert pwt._normalize_rfc3339_utc("2026-12-01T10:02:00.78Z", fallback) == "2026-12-01T10:02:00.78Z"
    for invalid_ts in ("20261201T100000Z", "2026-12-01T10:00Z", "2026-02-31T10:00:00Z", "yesterdayZ"):
        assert pwt._normalize_rfc3339_utc(invalid_ts, fallback) == fallback, invalid_ts
        bad_turn = {
            "format": 1,
            "session_id": "s1",
            "turn_uuid": "t1",
            "seq": 0,
            "ts": invalid_ts,
            "role": "user",
            "blocks": [{"block_type": "text", "text": "x"}],
            "harness": "agy",
        }
        with pytest.raises(pwt.PreserveError):
            pwt._validate_turn(bad_turn)

    # 2. Spool turn containing literal U+2028 / U+2029 / U+0085 inside JSON text must rewrite cleanly!
    _, primary, wt, _ = _setup_primary_and_worktree(tmp_path, "u2028")
    primary_real = os.path.realpath(str(primary))
    wt_real = os.path.realpath(str(wt))

    fhome = tmp_path / "fhome"
    (fhome / "spool" / "claude").mkdir(parents=True)
    sp_u2028 = fhome / "spool" / "claude" / "unicode-sep.funes.jsonl"
    tricky_text = "before\u2028middle\u2029next\x85end"
    raw_line = (
        '{"format":1,"session_id":"u-sess","cwd":'
        + json.dumps(wt_real)
        + ',"turn_uuid":"tu1","seq":0,"ts":"2026-12-10T10:00:00Z","role":"user","blocks":[{"block_type":"text","text":"'
        + tricky_text
        + '"}],"harness":"claude"}\n'
    )
    # Confirm str.splitlines() WOULD break raw_line into 4 pieces, proving the regression test is real!
    assert len(raw_line.splitlines()) == 4
    sp_u2028.write_bytes(raw_line.encode("utf-8"))

    res = pwt.preserve(
        raw_repo=str(primary),
        raw_wt=str(wt),
        raw_out_dir=None,
        raw_funes_home=str(fhome),
        raw_claude_dir=str(tmp_path / "no-c"),
        raw_pi_dir=str(tmp_path / "no-p"),
        raw_gemini_dir=str(tmp_path / "no-g"),
    )
    assert res["rewritten_spools"] == 1
    rewritten_obj = json.loads(sp_u2028.read_bytes().decode("utf-8").split("\n")[0])
    assert rewritten_obj["cwd"] == primary_real
    assert rewritten_obj["blocks"][0]["text"] == tricky_text

    # 3. Symlinked FUNES_HOME ancestor is refused with a warning and never writes through the symlink.
    real_outside = tmp_path / "real_outside_fhome"
    (real_outside / "spool" / "agy").mkdir(parents=True)
    outside_sp = real_outside / "spool" / "agy" / "untouched.funes.jsonl"
    outside_body = json.dumps({"format": 1, "session_id": "s", "cwd": wt_real, "turn_uuid": "t", "seq": 0, "ts": "2026-12-10T10:00:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "x"}], "harness": "agy"}) + "\n"
    outside_sp.write_text(outside_body, encoding="utf-8")
    sym_parent = tmp_path / "sym_fhome_link"
    os.symlink(str(real_outside), str(sym_parent))

    res_sym = pwt.preserve(
        raw_repo=str(primary),
        raw_wt=str(wt),
        raw_out_dir=None,
        raw_funes_home=str(sym_parent),
        raw_claude_dir=str(tmp_path / "no-c"),
        raw_pi_dir=str(tmp_path / "no-p"),
        raw_gemini_dir=str(tmp_path / "no-g"),
    )
    assert res_sym["rewritten_spools"] == 0
    assert any("symlink" in w for w in res_sym["warnings"])
    assert outside_sp.read_text(encoding="utf-8") == outside_body

    # 4. Concurrent spool replacement TOCTOU: mid-flight update retries once on fresh content;
    #    continuous concurrent replacement leaves the newer file intact and emits a warning.
    fhome_race = tmp_path / "fhome_race"
    (fhome_race / "spool" / "pi").mkdir(parents=True)
    race_sp = fhome_race / "spool" / "pi" / "race.funes.jsonl"
    turn1 = json.dumps({"format": 1, "session_id": "rs", "cwd": wt_real, "turn_uuid": "t1", "seq": 0, "ts": "2026-12-10T10:00:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "v1"}], "harness": "pi"}) + "\n"
    turn2 = turn1 + json.dumps({"format": 1, "session_id": "rs", "cwd": wt_real, "turn_uuid": "t2", "seq": 1, "ts": "2026-12-10T10:00:05Z", "role": "assistant", "blocks": [{"block_type": "text", "text": "v2-appended-mid-flight"}], "harness": "pi"}) + "\n"
    race_sp.write_text(turn1, encoding="utf-8")

    real_utime = pwt.os.utime
    inject_calls = {"n": 0}

    def racing_utime(p, *a, **kw):
        real_utime(p, *a, **kw)
        if inject_calls["n"] == 0:
            inject_calls["n"] += 1
            race_sp.write_text(turn2, encoding="utf-8")

    pwt.os.utime = racing_utime
    try:
        w_once: List[str] = []
        n_once = pwt._rewrite_pending_spools(fhome_race, wt_real, primary_real, w_once)
    finally:
        pwt.os.utime = real_utime

    assert n_once == 1 and w_once == []
    lines_after = [ln for ln in race_sp.read_text(encoding="utf-8").split("\n") if ln]
    assert len(lines_after) == 2
    assert all(json.loads(ln)["cwd"] == primary_real for ln in lines_after)
    assert "v2-appended-mid-flight" in lines_after[1]

    # Now simulate continuous replacement on both attempts -> newer file left untouched, warning recorded.
    race_sp.write_text(turn1, encoding="utf-8")
    final_newer = json.dumps({"format": 1, "session_id": "rs", "cwd": wt_real, "turn_uuid": "t9", "seq": 0, "ts": "2026-12-10T10:01:00Z", "role": "user", "blocks": [{"block_type": "text", "text": "keep-me"}], "harness": "pi"}) + "\n"
    step_n = {"n": 0}

    def always_racing_utime(p, *a, **kw):
        real_utime(p, *a, **kw)
        step_n["n"] += 1
        race_sp.write_text(final_newer, encoding="utf-8")
        real_utime(str(race_sp), (1800000000 + step_n["n"], 1800000000 + step_n["n"]))

    pwt.os.utime = always_racing_utime
    try:
        w_twice: List[str] = []
        n_twice = pwt._rewrite_pending_spools(fhome_race, wt_real, primary_real, w_twice)
    finally:
        pwt.os.utime = real_utime

    assert n_twice == 0
    assert any("changed concurrently" in w for w in w_twice)
    assert "keep-me" in race_sp.read_text(encoding="utf-8")


def test_sync_memory_offline_banner_repo_filter_and_store_busy_warning(tmp_path):
    repo = tmp_path / "offline-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    # Mixed-case origin URL: real `funes v1.17.0` matches `sessions --repo` case-sensitively!
    _git(repo, "remote", "add", "origin", "https://github.com/AcmeOrg/Alpha.git")
    (repo / "audit" / "decision").mkdir(parents=True)
    (repo / "audit" / "decision" / "2026-12-20--d1.md").write_text("## 2026-12-20 — D1\n\nBody.\n", encoding="utf-8")
    (repo / ".funes.toml").write_text('[memory]\nremote = "gs://team-bucket/alpha"\n', encoding="utf-8")
    _git(repo, "add", "audit", ".funes.toml")
    _git(repo, "commit", "-qm", "init")

    fhome = tmp_path / "fhome"
    (fhome / "spool" / "agy").mkdir(parents=True)
    (fhome / "spool" / "agy" / "busy.funes.jsonl").write_text("{}\n", encoding="utf-8")
    (fhome / "config.toml").write_text('[repo_remotes]\n"AcmeOrg/Alpha" = "gs://team-bucket/alpha"\n', encoding="utf-8")

    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    _write_exec(
        mock_bin / "funes",
        """#!/usr/bin/env bash
if [ "$1" = "config" ] && [ "$2" = "--help" ]; then echo "Usage: funes config"; exit 0; fi
if [ "$1" = "index" ] && [ "$2" = "--harness" ]; then
  # Simulate persistent EX_TEMPFAIL=75 across all retries
  exit 75
fi
if [ "$1" = "sessions" ]; then
  has_repo_flag=0
  repo_arg=""
  prev=""
  for a in "$@"; do
    if [ "$prev" = "--repo" ]; then
      has_repo_flag=1
      repo_arg="$a"
    fi
    prev="$a"
  done
  # Emulate funes v1.17.0 case-sensitive `s.repo.split_whitespace().any(|i| i == repo)`:
  # lowercased `--repo acmeorg/alpha` matches NOTHING!
  if [ "$has_repo_flag" = "1" ] && [ "$repo_arg" != "AcmeOrg/Alpha" ]; then
    printf 'no session in memory matches\\n'
    exit 0
  fi
  if printf '%s ' "$@" | grep -q -- '--current-repo'; then
    if [ "${MOCK_OFFLINE:-0}" = "1" ]; then
      printf 'remote gs://team-bucket/alpha unreachable — recalling from your local memory\\n'
      printf '[2026-12-20T10:00:00Z → 2026-12-20T10:01:00Z] agy AcmeOrg/Alpha 2 turns s-local-fallback\\n'
      printf -- '---\\n1 sessions\\n'
      exit 0
    fi
    if [ "$has_repo_flag" = "1" ]; then
      # `--current-repo --repo AcmeOrg/Alpha` returns exact-case sessions (including fork whose origin() printed upstream/alpha)
      printf '[2026-12-20T10:00:00Z → 2026-12-20T10:01:00Z] secondmate-audit AcmeOrg/Alpha 1 turns s-a1\\n'
      printf '[2026-12-20T10:04:00Z → 2026-12-20T10:05:00Z] pi upstream/alpha 3 turns s-fork-pi\\n'
      printf -- '---\\n2 sessions\\n'
      exit 0
    fi
    # Unfiltered `--current-repo` includes lowercase teammate push (`claude`), fork push (`pi`), and foreign `other/beta`
    printf '[2026-12-20T10:00:00Z → 2026-12-20T10:01:00Z] secondmate-audit AcmeOrg/Alpha 1 turns s-a1\\n'
    printf '[2026-12-20T10:01:00Z → 2026-12-20T10:02:00Z] claude acmeorg/alpha 2 turns s-teammate-lower\\n'
    printf '[2026-12-20T10:04:00Z → 2026-12-20T10:05:00Z] pi upstream/alpha 3 turns s-fork-pi\\n'
    printf '[2026-12-20T10:02:00Z → 2026-12-20T10:03:00Z] agy other/beta 2 turns s-foreign\\n'
    printf -- '---\\n4 sessions\\n'
    exit 0
  fi
  if [ "$has_repo_flag" = "1" ]; then
    # `--memory local --repo AcmeOrg/Alpha`: returns fork row whose origin() printed upstream/alpha
    printf '[2026-12-20T10:00:00Z → 2026-12-20T10:01:00Z] secondmate-audit AcmeOrg/Alpha 1 turns s-a1\\n'
    printf '[2026-12-20T10:04:00Z → 2026-12-20T10:05:00Z] pi upstream/alpha 3 turns s-fork-pi\\n'
    printf -- '---\\n2 sessions\\n'
    exit 0
  fi
  # Unfiltered `--memory local`
  printf '[2026-12-20T10:00:00Z → 2026-12-20T10:01:00Z] secondmate-audit AcmeOrg/Alpha 1 turns s-a1\\n'
  printf '[2026-12-20T10:01:00Z → 2026-12-20T10:02:00Z] claude acmeorg/alpha 2 turns s-local-lower\\n'
  printf '[2026-12-20T10:04:00Z → 2026-12-20T10:05:00Z] pi upstream/alpha 3 turns s-fork-pi\\n'
  printf '[2026-12-20T10:06:00Z → 2026-12-20T10:07:00Z] agy other/beta 2 turns s-local-foreign\\n'
  printf -- '---\\n4 sessions\\n'
  exit 0
fi
exit 0
""",
    )

    env = {
        **os.environ,
        "SM_FUNES_MEMORY": "1",
        "SM_SYNC_RETRY_DELAY": "0",
        "FUNES_HOME": str(fhome),
        "PATH": f"{mock_bin}:/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    # 1. Offline banner ("unreachable — recalling from your local memory") marks remote n/a and surfaces store_busy=1!
    r_off = subprocess.run(
        ["bash", str(BIN / "sync-memory.sh"), "--repo", str(repo), "--yes"],
        env={**env, "MOCK_OFFLINE": "1"},
        capture_output=True,
        text=True,
    )
    assert r_off.returncode == 0, (r_off.stdout, r_off.stderr)
    assert "secondmate-audit=1/n/a" in r_off.stdout
    assert "claude=1/n/a" in r_off.stdout
    assert "pi=1/n/a" in r_off.stdout
    assert "agy=0/n/a" in r_off.stdout
    assert "store_busy=1" in r_off.stdout

    # 2. Online: mixed-case `AcmeOrg/Alpha`, lowercased `acmeorg/alpha`, and fork `upstream/alpha` all count accurately
    #    without double-counting `s-a1`, while foreign `other/beta` stays 0/0!
    r_on = subprocess.run(
        ["bash", str(BIN / "sync-memory.sh"), "--repo", str(repo), "--yes"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_on.returncode == 0, (r_on.stdout, r_on.stderr)
    assert "secondmate-audit=1/1" in r_on.stdout
    assert "claude=1/1" in r_on.stdout
    assert "pi=1/1" in r_on.stdout
    assert "agy=0/0" in r_on.stdout
