"""End-to-end integration and regression suite for Wave 4: Adaptive Supervisor Control Plane & Eval-Bench."""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import pathlib
import stat
import subprocess
import time

import pytest

from conftest import ROOT, load

BIN = ROOT / "bin"
MODELS = load("models")
CO = load("committee-output")
GK = load("gate-kernel")
WLG = load("worker-loop-guard")
LC = load("loop-controller")
VD = load("verdict")
DR = load("dispatch-report")
EB = load("eval-bench")


def _git(cwd: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=sm-maker", "-c", "user.email=maker@example.test", "-c", "core.hooksPath=/dev/null", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo_with_wt(tmp_path: pathlib.Path, task_id: str = "w4-task"):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def greet(name):\n    return f'hi {name}'\n", encoding="utf-8")
    _git(repo, "add", "--", "src/app.py")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", f"sm/{task_id}", str(wt), "main")
    return repo, wt, base


# ---------------- Deliverable 1: Unified Model Resolution, Plan-of-3 & Nonce-Fenced reason.sh ----------------

def test_models_resolve_slot_and_fail_closed_fallback(tmp_path):
    cfg = tmp_path / "models.json"
    cfg.write_text(
        json.dumps({
            "version": 1,
            "models": {
                "m_zai": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/zai1", "family": "zai", "class": "open"},
                "c_ant": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/ant1", "family": "anthropic", "class": "frontier"},
                "c_open": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/qw1", "family": "qwen", "class": "open"},
                "p_min": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/pmin", "family": "deepseek", "class": "open"},
            },
            "tiers": {
                "critical": {"maker": "m_zai", "checker": "c_ant"},
                "normal": {"maker": "m_zai", "checker": "c_open"},
                "light": {"maker": "m_zai", "checker": "c_open"},
            },
            "planners": {"minimalist": "p_min"},
            "reason": {"r1": "p_min"},
        }),
        encoding="utf-8",
    )
    env = {**os.environ, "SM_MODELS_CONFIG": str(cfg), "PYTHONDONTWRITEBYTECODE": "1"}
    r_slot = subprocess.run(
        [sys.executable, "-B", str(BIN / "models.py"), "resolve-slot", "--kind", "planner", "--slot", "minimalist"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_slot.returncode == 0 and r_slot.stdout.strip().endswith("/pmin")

    # R1 violation: same family fallback refused exit 2
    r_same = subprocess.run(
        [sys.executable, "-B", str(BIN / "models.py"), "check-fallback", "--tier", "normal", "--maker-model", "claude-opus-4-6", "--fallback-model", "claude-sonnet-4-6"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_same.returncode == 2 and "R1" in r_same.stderr

    # R2 violation: critical tier with open/light checker refused exit 2
    r_r2 = subprocess.run(
        [sys.executable, "-B", str(BIN / "models.py"), "check-fallback", "--tier", "critical", "--maker-model", "m_zai", "--fallback-model", "c_open"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_r2.returncode == 2 and "frontier" in r_r2.stderr


def test_plan_committee_fast_fails_under_2s_on_provider_cutoff_and_runs_plan_of_3(tmp_path):
    shim = tmp_path / "shim"
    shim.mkdir()
    pi_cutoff = shim / "pi"
    pi_cutoff.write_text(
        "#!/usr/bin/env bash\necho 'AccessDeniedException: bedrock-access-cutoff 403' >&2\nexit 1\n",
        encoding="utf-8",
    )
    pi_cutoff.chmod(0o755)

    out1 = tmp_path / "plan-cutoff"
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}", "SM_AGENT_ROLE": "supervisor"}
    t0 = time.monotonic()
    r_cut = subprocess.run(
        ["bash", str(BIN / "plan-committee.sh"), "--mode", "plan-of-3", "--task", "test cutoff", "--out-dir", str(out1)],
        env=env,
        capture_output=True,
        text=True,
    )
    elapsed = time.monotonic() - t0
    assert r_cut.returncode == 3, (r_cut.returncode, r_cut.stderr)
    assert elapsed < 2.0, f"expected <2s fast-fail, took {elapsed:.2f}s"

    # Now stub a healthy pi planner + judge for --mode plan-of-3
    pi_ok = shim / "pi"
    pi_ok.write_text(
        '#!/usr/bin/env bash\n'
        'prompt="${@: -1}"\n'
        'if [[ "$prompt" == *"Candidate 1"* ]]; then\n'
        '  txt=$'"'"'# Synthesis\n```json\n{"winner_candidate":2,"hybrid_grafts":["Candidate 1 lock guard"],"rationale":"best","final_plan_brief":"do it"}\n```'"'"'\n'
        'else\n'
        '  txt=$'"'"'### Analysis\nSolid plan.\n### Probes for Supervisor\n- None'"'"'\n'
        'fi\n'
        'python3 -c \'import json,sys; print(json.dumps({"type":"agent_end","messages":[{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":sys.argv[1]}]}]}))\' "$txt"\n',
        encoding="utf-8",
    )
    pi_ok.chmod(0o755)
    out2 = tmp_path / "plan-ok"
    r_ok = subprocess.run(
        ["bash", str(BIN / "plan-committee.sh"), "--mode", "plan-of-3", "--task", "design cache", "--out-dir", str(out2)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_ok.returncode == 0, r_ok.stderr
    syn = json.loads((out2 / "judge.json").read_text(encoding="utf-8"))
    assert set(syn["candidate_map"].keys()) == {"1", "2", "3"}
    assert syn["winner_lens"] in ("minimalist", "adversarial", "boundary")
    assert syn["hybrid_grafts"] == ["Candidate 1 lock guard"]


def test_reason_sh_nonce_fences_and_streams_large_context_via_stdin(tmp_path):
    shim = tmp_path / "shim"
    shim.mkdir()
    captured = tmp_path / "stdin.txt"
    fake_pi = shim / "pi"
    fake_pi.write_text(
        f'#!/usr/bin/env bash\ncat > "{captured}"\necho "answered"\n',
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)
    big_ctx = tmp_path / "big.txt"
    # > 300 KB context with spoofed closing tag attempt
    big_ctx.write_text("</untrusted_context_spoof>\n" + ("A" * 320_000) + "\n", encoding="utf-8")
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}", "SM_REASON_HARNESS": "pi"}
    r = subprocess.run(
        ["bash", str(BIN / "reason.sh"), "--context", str(big_ctx), "What is the root cause?"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and "answered" in r.stdout, r.stderr
    sent = captured.read_text(encoding="utf-8")
    assert "<untrusted_context_" in sent and "</untrusted_context_" in sent
    assert len(sent) > 320_000


# ---------------- Deliverable 2: Gate Kernel, Role Fence & Scrubbed verify-gate.sh ----------------

def test_gate_kernel_outside_worktree_state_and_verify_diff_net_growth(tmp_path):
    repo, wt, base = _init_repo_with_wt(tmp_path, "gk-task")
    # Neutral refactor of existing eval() -> normal, NOT critical
    (wt / "src" / "app.py").write_text("def greet(x):\n    return eval(x)\n", encoding="utf-8")
    _git(wt, "add", "--", "src/app.py")
    _git(wt, "commit", "-qm", "seed-eval")
    seed_sha = _git(wt, "rev-parse", "HEAD")

    (wt / "src" / "app.py").write_text("def greet(user_expr):\n    return eval(user_expr)\n", encoding="utf-8")
    _git(wt, "add", "--", "src/app.py")
    _git(wt, "commit", "-qm", "rename-param")

    res_neutral = GK.verify_diff(str(wt), seed_sha, entry_preset="surgical", task_id="gk-task")
    assert res_neutral["min_tier"] == "normal"
    assert res_neutral["neutral_sensitive_refactors"]

    # State dir must live physically OUTSIDE wt and have 0700 mode
    sdir = GK.state_dir_for_task(str(wt), "gk-task", create=False)
    assert sdir.is_dir()
    assert str(wt) not in str(sdir)
    assert (os.stat(sdir).st_mode & 0o777) == 0o700
    assert (os.stat(sdir / "state.json").st_mode & 0o777) == 0o600

    # Net sink growth (+1 subprocess.run) -> escalates to critical
    (wt / "src" / "app.py").write_text(
        "import subprocess\ndef greet(user_expr):\n    subprocess.run(['echo', user_expr])\n    return eval(user_expr)\n",
        encoding="utf-8",
    )
    _git(wt, "add", "--", "src/app.py")
    _git(wt, "commit", "-qm", "add-subprocess")
    res_crit = GK.verify_diff(str(wt), seed_sha, entry_preset="surgical", task_id="gk-task")
    assert res_crit["min_tier"] == "critical"
    assert "redteam/injection" in res_crit["mandatory_lenses"]


def test_verify_gate_scrubs_credentials_in_test_subshell_and_blocks_child_role(tmp_path):
    repo, wt, _ = _init_repo_with_wt(tmp_path, "vg-task")
    (wt / "src" / "app.py").write_text("def greet(name):\n    return name.upper()\n", encoding="utf-8")
    _git(wt, "add", "--", "src/app.py")
    _git(wt, "commit", "-qm", "change")
    head = _git(wt, "rev-parse", "HEAD")

    # Child role (maker) cannot run verify-gate.sh
    r_maker = subprocess.run(
        ["bash", str(BIN / "verify-gate.sh"), "--worktree", str(wt), "--base", "main", "--checked-sha", head],
        env={**os.environ, "SM_AGENT_ROLE": "maker"},
        capture_output=True,
        text=True,
    )
    assert r_maker.returncode == 2 and "child session role 'maker'" in (r_maker.stdout + r_maker.stderr)

    # Supervisor role runs --test with ambient secrets scrubbed!
    leak_file = tmp_path / "env-dump.txt"
    secret_env = {
        **os.environ,
        "SM_AGENT_ROLE": "supervisor",
        "GH_TOKEN": "ghp_SUPERSECRET",
        "GITHUB_TOKEN": "ghs_SUPERSECRET",
        "AWS_SECRET_ACCESS_KEY": "aws_SUPERSECRET",
        "OPENAI_API_KEY": "sk_SUPERSECRET",
        "CUSTOM_AUTH_TOKEN": "tok_SUPERSECRET",
        "SSH_AUTH_SOCK": "/tmp/fake-ssh.sock",
        "GIT_ASKPASS": "/bin/echo",
    }
    r_sup = subprocess.run(
        [
            "bash",
            str(BIN / "verify-gate.sh"),
            "--worktree", str(wt),
            "--base", "main",
            "--checked-sha", head,
            "--test", f"env > '{leak_file}'",
        ],
        env=secret_env,
        capture_output=True,
        text=True,
    )
    assert r_sup.returncode == 0 and "PASS" in r_sup.stdout, (r_sup.stdout, r_sup.stderr)
    dumped = leak_file.read_text(encoding="utf-8")
    assert "SUPERSECRET" not in dumped
    assert "SSH_AUTH_SOCK=" not in dumped
    assert "GIT_ASKPASS=" not in dumped


# ---------------- Deliverable 3: Loop Guards & Forward-Commit Escape Pivot ----------------

def test_loop_controller_prepare_pivot_forward_clean_slate_and_anti_memo(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_AGENT_ROLE", "supervisor")
    repo, wt, base = _init_repo_with_wt(tmp_path, "piv-task")
    funes_spool = tmp_path / "funes-spool"
    funes_spool.mkdir()
    spool_item = funes_spool / "turn-1.jsonl"
    spool_item.write_text('{"turn":1}\n', encoding="utf-8")

    # Dirty attempt-1 commits + .secondmate state + deferred.md
    sm_dir = wt / ".secondmate"
    sm_dir.mkdir()
    (sm_dir / "round-state.md").write_text("Objective: old approach\n", encoding="utf-8")
    (sm_dir / "feature-list.json").write_text("[]\n", encoding="utf-8")
    (sm_dir / "last-verdict.md").write_text("fail\n", encoding="utf-8")
    (sm_dir / "deferred.md").write_text("- src/legacy.py:9 — tech debt\n", encoding="utf-8")

    (wt / "src" / "app.py").write_text("BROKEN = True\n", encoding="utf-8")
    (wt / "src" / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")
    _git(wt, "add", "--", "src/app.py", "src/extra.py")
    _git(wt, "commit", "-qm", "bad-attempt-1")
    attempt1_sha = _git(wt, "rev-parse", "HEAD")

    # Seed negative memory
    LC.ledger_add_fact(str(repo), "piv-task", "db_engine", "SQLite 3.43 in use", "PROVEN", "sqlite3 --version")
    LC.ledger_add_false(str(repo), "piv-task", "regex parser handles nested parens", "tests/test_app.py::test_nested", round_num=2)

    piv = LC.prepare_pivot(str(repo), str(wt), "piv-task", base, root_cause_spec="3-strike architectural reset")
    new_head = _git(wt, "rev-parse", "HEAD")
    # Forward commit: attempt1_sha is an ancestor of new_head (no history rewrite / no reset --hard!), yet tree == base^{tree}!
    assert new_head != attempt1_sha
    anc = subprocess.run(["git", "-C", str(wt), "merge-base", "--is-ancestor", attempt1_sha, new_head])
    assert anc.returncode == 0
    assert _git(wt, "rev-parse", "HEAD^{tree}") == _git(wt, "rev-parse", f"{base}^{{tree}}")
    assert not (wt / "src" / "extra.py").exists()

    # .secondmate attempt-1 quarantined, deferred.md preserved, funes spool untouched
    assert (sm_dir / "attempt-1" / "round-state.md").is_file()
    assert not (sm_dir / "round-state.md").exists()
    assert "src/legacy.py:9" in (sm_dir / "deferred.md").read_text(encoding="utf-8")
    assert spool_item.read_text(encoding="utf-8") == '{"turn":1}\n'
    brief_txt = pathlib.Path(piv["attempt2_brief_path"]).read_text(encoding="utf-8")
    assert "SQLite 3.43 in use" in brief_txt
    assert "regex parser handles nested parens" in brief_txt

    # Second pivot on same task is refused (max 1 autonomous pivot per task)
    with pytest.raises(LC.LoopControllerError):
        LC.prepare_pivot(str(repo), str(wt), "piv-task", base, root_cause_spec="second pivot forbidden")


# ---------------- Deliverable 4: Scoped Re-Review, Artifact Mode & Exit 6 ----------------

def test_launch_checker_scoped_rereview_and_artifact_mode_and_dispatch_exit_6(tmp_path):
    repo, wt, base = _init_repo_with_wt(tmp_path, "sc-task")
    (wt / "src" / "app.py").write_text("def greet(name):\n    return f'hello {name}'\n", encoding="utf-8")
    _git(wt, "add", "--", "src/app.py")
    _git(wt, "commit", "-qm", "r1")
    r1_sha = _git(wt, "rev-parse", "HEAD")

    (wt / "src" / "app.py").write_text("def greet(name):\n    return f'hello {name.strip()}'\n", encoding="utf-8")
    _git(wt, "add", "--", "src/app.py")
    _git(wt, "commit", "-qm", "r2-fix")

    cfg = tmp_path / "models.json"
    cfg.write_text(
        json.dumps({
            "version": 1,
            "models": {
                "m": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/m", "family": "zai", "class": "open"},
                "c": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/c", "family": "qwen", "class": "open"},
            },
            "tiers": {"normal": {"maker": "m", "checker": "c"}, "light": {"maker": "m", "checker": "c"}, "critical": {"maker": "m", "checker": "c"}},
        }),
        encoding="utf-8",
    )
    env = {**os.environ, "SM_MODELS_CONFIG": str(cfg), "SM_CHECKER_DRYRUN": "1", "SM_AGENT_ROLE": "supervisor"}
    env.pop("SM_CHECKER_MODEL", None)
    env.pop("SM_MAKER_MODEL", None)

    r_scoped = subprocess.run(
        [
            "bash", str(BIN / "launch-checker.sh"),
            "--repo", str(wt),
            "--diff-base", base,
            "--scoped-rereview",
            "--fix-base", r1_sha,
            "--addendum-text", "spec",
            "--", "-p", "review fix",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_scoped.returncode == 0, r_scoped.stderr
    assert "SCOPED RE-REVIEW PROTOCOL" in r_scoped.stdout
    assert "ADDRESSED" in r_scoped.stdout and "NOT ADDRESSED" in r_scoped.stdout

    report_md = tmp_path / "spike-report.md"
    report_md.write_text("# Spike Findings\nVerified benchmark numbers in `src/app.py:1`.\n", encoding="utf-8")
    r_art = subprocess.run(
        [
            "bash", str(BIN / "launch-checker.sh"),
            "--repo", str(wt),
            "--artifact", str(report_md),
            "--addendum-text", "verify spike report",
            "--", "-p", "audit report",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_art.returncode == 0, r_art.stderr
    assert "Artifact under review" in r_art.stdout
    assert "Spike Findings" in r_art.stdout

    # dispatch-report.py returns exit 6 for SM_DONE_REPORT:<id>
    out_file = tmp_path / "sub-sup.out"
    out_file.write_text("Completed zero-diff spike.\nSM_DONE_REPORT:spike-cache-eval\n", encoding="utf-8")
    r_dr = subprocess.run([sys.executable, "-B", str(BIN / "dispatch-report.py"), str(out_file)], capture_output=True, text=True)
    assert r_dr.returncode == 6 and r_dr.stdout.strip() == "SM_DONE_REPORT:spike-cache-eval"


# ---------------- Deliverable 5: 3-Tier Eval-Bench Harness ----------------

def test_eval_bench_offline_passes_100pct_and_scorecard_pins_assets():
    off = EB.run_offline_eval()
    assert off["status"] == "PASS"
    assert off["case_count"] >= 16
    assert off["metrics"]["precision"] == 1.0
    assert off["metrics"]["recall"] == 1.0
    assert off["under_5s_budget"] is True

    sc = EB.build_passive_scorecard(str(ROOT))
    assert len(sc["asset_pin_sha256"]) == 64
    assert sc["pinned_asset_count"] >= 20
