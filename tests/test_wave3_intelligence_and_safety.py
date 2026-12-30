"""Comprehensive pytest suite for Wave 3 autonomous intelligence & kernel safety tools."""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import pathlib
import shutil
import subprocess

import pytest
from conftest import ROOT

BIN = ROOT / "bin"


def _clean_env(**overrides: str) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "SM_TEAM_MODE", "SM_CLAIM_LEDGER", "SM_LOOP_STATE", "SM_OS_SANDBOX")
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(overrides)
    return env


def _init_git_repo(path: pathlib.Path) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    env = _clean_env()
    subprocess.run(["git", "-C", str(path), "init", "-q", "-b", "main"], check=True, env=env)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True, env=env)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Tester"], check=True, env=env)
    return path


def _write_models_cfg(dst: pathlib.Path) -> pathlib.Path:
    dst.write_text(
        json.dumps({
            "version": 1,
            "models": {
                "m-frontier": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/selfcheck-frontier", "family": "anthropic", "class": "frontier"},
                "m-open": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/selfcheck-open", "family": "qwen", "class": "open"},
                "m-light": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/selfcheck-light", "family": "anthropic", "class": "light"},
                "m-maker": {"profile": "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/selfcheck-maker", "family": "zai", "class": "open"},
            },
            "tiers": {
                "critical": {"maker": "m-maker", "checker": "m-frontier"},
                "normal": {"maker": "m-maker", "checker": "m-open"},
                "light": {"maker": "m-maker", "checker": "m-light"},
            },
        }),
        encoding="utf-8",
    )
    return dst


# ---- 1. New Specialist Lenses, route-lenses.py & launch-checker.sh --auto-lenses --------------------

@pytest.mark.parametrize(
    "role,sublens",
    [
        ("redteam", "ci-workflows"),
        ("qa", "concurrency-races"),
        ("qa", "migration-compat"),
    ],
)
def test_wave3_specialist_lenses_registered_and_loadable(role: str, sublens: str, tmp_path: pathlib.Path) -> None:
    lens_md = BIN / "lenses" / role / f"{sublens}.md"
    router_md = BIN / "lenses" / role / "ROUTER.md"
    reference_md = ROOT / "docs" / "REFERENCE.md"

    assert lens_md.is_file()
    txt = lens_md.read_text(encoding="utf-8")
    assert txt.startswith("# "), f"{lens_md} must start with H1 header (no YAML frontmatter)"
    assert f"[{sublens}]({sublens}.md)" in router_md.read_text(encoding="utf-8")
    assert sublens in reference_md.read_text(encoding="utf-8")

    models_cfg = _write_models_cfg(tmp_path / "models.json")
    env = _clean_env(SM_MODELS_CONFIG=str(models_cfg), SM_CHECKER_DRYRUN="1")
    r = subprocess.run(
        [str(BIN / "launch-checker.sh"), "--addendum-text", "spec", "--lens", f"{role}/{sublens}", "--", "-p", "review"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert f"named lens '{role}/{sublens}'" in r.stdout


def test_route_lenses_and_launch_checker_auto_lenses(tmp_path: pathlib.Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    (repo / "service.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_env())
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1"], check=True, env=_clean_env())

    act_dir = repo / ".github" / "actions" / "build"
    act_dir.mkdir(parents=True)
    (act_dir / "action.yml").write_text('runs:\n  steps:\n    - run: echo "${{ github.event.issue.title }}"\n', encoding="utf-8")
    (repo / "Pipfile").write_text("[packages]\nrequests = '*'\n", encoding="utf-8")
    (repo / "service.py").write_text(
        "@app.post('/admin')\nasync def run_cmd(x):\n    uid = session['uid']\n    eval('1+1')\n    return uid\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_env())
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c2"], check=True, env=_clean_env())

    p = subprocess.run(
        [sys.executable, "-B", str(BIN / "route-lenses.py"), "--repo", str(repo), "--base", "HEAD~1", "--json"],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    rep = json.loads(p.stdout)
    assert rep["recommended_tier"] == "critical"
    for expected in ("redteam/ci-workflows", "redteam/access-control", "redteam/injection", "redteam/secrets-supply-chain"):
        assert expected in rep["lenses"], f"missing {expected} in {rep['lenses']}"

    # Exercise route_lenses on .md prompt file outside bin/ + reject git `:(exclude)` pathspec magic!
    p_prompt_dir = repo / "prompts"
    p_prompt_dir.mkdir()
    (p_prompt_dir / "system_prompt.md").write_text("System rules\n", encoding="utf-8")
    r_llm = subprocess.run(
        [sys.executable, "-B", str(BIN / "route-lenses.py"), "--repo", str(repo), "--paths", "prompts/system_prompt.md", "--json"],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "redteam/llm" in json.loads(r_llm.stdout)["lenses"]

    r_magic = subprocess.run(
        [sys.executable, "-B", str(BIN / "route-lenses.py"), "--repo", str(repo), "--base", "HEAD~1", "--paths", "service.py", ":(exclude)Pipfile"],
        env=_clean_env(),
        capture_output=True,
        text=True,
    )
    assert r_magic.returncode == 2

    # Exercise real launch-checker.sh --auto-lenses --auto-tier --write-lenses /tmp/... (verifying /tmp symlink works & explicit --lens dedups!)
    models_cfg = _write_models_cfg(tmp_path / "models.json")
    tmp_csv = pathlib.Path(f"/tmp/sm-pytest-lenses-{os.getpid()}.csv")
    try:
        lc = subprocess.run(
            [
                str(BIN / "launch-checker.sh"),
                "--addendum-text",
                "spec",
                "--repo",
                str(repo),
                "--diff-base",
                "HEAD~1",
                "--lens",
                "redteam/ci-workflows",
                "--auto-lenses",
                "--auto-tier",
                "--write-lenses",
                str(tmp_csv),
                "--",
                "-p",
                "review",
            ],
            env=_clean_env(SM_MODELS_CONFIG=str(models_cfg), SM_CHECKER_DRYRUN="1", SM_CHECKER_MODEL="", SM_MAKER_MODEL=""),
            capture_output=True,
            text=True,
        )
        assert lc.returncode == 0, lc.stderr
        assert lc.stdout.count("named lens 'redteam/ci-workflows'") == 1
        assert "application-inference-profile/selfcheck-frontier" in lc.stdout
        assert "redteam/ci-workflows" in tmp_csv.read_text(encoding="utf-8")
    finally:
        if tmp_csv.exists():
            tmp_csv.unlink()


# ---- 2. repo-map.py & plan-committee.sh --------------------------------------------------------------

def test_repo_map_strips_bodies_boosts_focus_and_isolates_subdir_cache(tmp_path: pathlib.Path) -> None:
    repo = _init_git_repo(tmp_path / "rmrepo")
    (repo / "src" / "utils").mkdir(parents=True)
    (repo / "src" / "components").mkdir(parents=True)
    (repo / "src" / "utils" / "helper.ts").write_text(
        "export function formatCurrency(cents: number): string {\n  const sec = 'TS_SECRET_BODY';\n  return String(cents);\n}\n",
        encoding="utf-8",
    )
    (repo / "src" / "components" / "Button.tsx").write_text(
        "import { formatCurrency } from '../utils/helper';\nexport function Button(): string { return formatCurrency(10); }\n",
        encoding="utf-8",
    )
    (repo / "alpha.py").write_text(
        "class OrderEngine:\n"
        "    def execute(self, qty: int) -> bool:\n"
        "        internal_secret = 'DO_NOT_LEAK_BODY_99'\n"
        "        return qty > 0\n",
        encoding="utf-8",
    )
    sub = repo / "subpkg"
    sub.mkdir()
    (sub / "beta.go").write_text(
        'package subpkg\nfunc ProcessOrder(id string) error {\n  secret := "GO_SECRET_BODY"\n  return nil\n}\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_env())
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=_clean_env())

    # Subdir cache query MUST NOT poison root repo cache query!
    r_sub = subprocess.run(
        [sys.executable, "-B", str(BIN / "repo-map.py"), "--repo", str(sub), "--max-tokens", "400", "--cache", "--json"],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    d_sub = json.loads(r_sub.stdout)
    assert "OrderEngine" not in d_sub["rendered"]

    # Root query with --focus boosts Button.tsx #1 AND its `../utils/helper` neighbor #2, then hits cache on repeat!
    r_root = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BIN / "repo-map.py"),
            "--repo",
            str(repo),
            "--focus",
            "src/components/Button.tsx",
            "--max-tokens",
            "400",
            "--cache",
            "--json",
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    d_root = json.loads(r_root.stdout)
    assert d_root["cache_hit"] is False
    assert d_root["files"][0]["path"] == "src/components/Button.tsx"
    assert d_root["files"][1]["path"] == "src/utils/helper.ts"
    assert "OrderEngine" in d_root["rendered"]
    assert "DO_NOT_LEAK_BODY_99" not in d_root["rendered"]
    assert "GO_SECRET_BODY" not in d_root["rendered"]
    assert "TS_SECRET_BODY" not in d_root["rendered"]

    r_root_cached = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BIN / "repo-map.py"),
            "--repo",
            str(repo),
            "--focus",
            "src/components/Button.tsx",
            "--max-tokens",
            "400",
            "--cache",
            "--json",
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(r_root_cached.stdout)["cache_hit"] is True

    # plan-committee.sh rejects invalid SM_COMMITTEE_REPOMAP and >200000 --repo-map-max-tokens
    r_bad_env = subprocess.run(
        [str(BIN / "plan-committee.sh"), "--task", "x", "--out-dir", str(tmp_path / "p1")],
        env=_clean_env(SM_COMMITTEE_REPOMAP="false"),
        capture_output=True,
        text=True,
    )
    assert r_bad_env.returncode == 2
    r_bad_tok = subprocess.run(
        [str(BIN / "plan-committee.sh"), "--task", "x", "--out-dir", str(tmp_path / "p2"), "--repo-map-max-tokens", "300000"],
        env=_clean_env(),
        capture_output=True,
        text=True,
    )
    assert r_bad_tok.returncode == 2


# ---- 3. contract-diff.py -----------------------------------------------------------------------------

def test_contract_diff_py_kwonly_posonly_and_ts_generics(tmp_path: pathlib.Path) -> None:
    repo = _init_git_repo(tmp_path / "cdrepo")
    (repo / "api.py").write_text(
        "import argparse\n"
        "from pydantic import BaseModel, Field\n"
        "class CustomError(Exception):\n    pass\n"
        "class OrderReq(BaseModel):\n    order_id: str\n"
        "def fetch(url: str, timeout: int = 30) -> str:\n    return url\n"
        "def connect(host: str, port: int = 443) -> str:\n    return host\n"
        "def cli():\n"
        "    p = argparse.ArgumentParser()\n"
        "    sub = p.add_subparsers(dest='cmd')\n"
        "    r = sub.add_parser('release')\n"
        "    r.add_argument('--token', required=True)\n"
        "    hb = sub.add_parser('heartbeat')\n"
        "    hb.add_argument('--token', default=None)\n"
        "if __name__ == '__main__':\n"
        "    mp = argparse.ArgumentParser()\n"
        "    msub = mp.add_subparsers(dest='mcmd')\n"
        "    adm = msub.add_parser('admin')\n"
        "    adm.add_argument('--audit-key', required=False)\n",
        encoding="utf-8",
    )
    (repo / "sdk.ts").write_text(
        'const RX = /"/g;\n'
        "export interface Config {\n  meta: { id: string };\n}\n"
        "export interface ChildCfg extends Omit<{ id: string }, 'id'> {\n  secret?: string;\n}\n"
        "export function onEvent<T, R = (item: T) => string>(cb: Box<(ev: string) => void, K = string>): void {}\n"
        "export function send(meta: Record<string, unknown>, opts?: string): void {}\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_env())
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v1"], check=True, env=_clean_env())

    # Unchanged generic TS param (reformatted multiline) + brand-new subcommand `reap --stale-after` + brand-new file -> 0 breaking!
    (repo / "api.py").write_text(
        "import argparse\n"
        "from pydantic import BaseModel, Field\n"
        "class CustomError(Exception):\n    pass\n"
        "class OrderReq(BaseModel):\n    order_id: str\n    priority: int = Field(default=1)\n"
        "def fetch(url: str, timeout: int = 30) -> str:\n    return url\n"
        "def connect(host: str, port: int = 443) -> str:\n    return host\n"
        "def cli():\n"
        "    p = argparse.ArgumentParser()\n"
        "    sub = p.add_subparsers(dest='cmd')\n"
        "    r = sub.add_parser('release')\n"
        "    r.add_argument('--token', required=True)\n"
        "    hb = sub.add_parser('heartbeat')\n"
        "    hb.add_argument('--token', default=None)\n"
        "    rp = sub.add_parser('reap')\n"
        "    rp.add_argument('--stale-after', required=True)\n"
        "if __name__ == '__main__':\n"
        "    mp = argparse.ArgumentParser()\n"
        "    msub = mp.add_subparsers(dest='mcmd')\n"
        "    adm = msub.add_parser('admin')\n"
        "    adm.add_argument('--audit-key', required=False)\n",
        encoding="utf-8",
    )
    (repo / "new_tool.py").write_text(
        "import argparse\ndef main():\n    p = argparse.ArgumentParser()\n    p.add_argument('--base', required=True)\n",
        encoding="utf-8",
    )
    (repo / "sdk.ts").write_text(
        'const RX = /"/g;\n'
        "export interface Config {\n  meta: { id: string };\n}\n"
        "export interface ChildCfg extends Omit<{ id: string }, 'id'> {\n  secret?: string;\n}\n"
        "export function onEvent<T, R = (item: T) => string>(\n  cb: Box<(ev: string) => void, K = string>\n): void {}\n"
        'export function send(\n  meta: Record<string, unknown>,\n  opts?: string,\n  retry?: number,\n  url: string = "https://api.example.com"\n): void {}\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_env())
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v1.1"], check=True, env=_clean_env())
    r_add = subprocess.run(
        [sys.executable, "-B", str(BIN / "contract-diff.py"), "--repo", str(repo), "--base", "HEAD~1", "--fail-on-breaking", "--json"],
        env=_clean_env(),
        capture_output=True,
        text=True,
    )
    assert r_add.returncode == 0, r_add.stdout

    # Breaking: delete CustomError, add Pydantic required Field(gt=0), delete `release --token` while `heartbeat --token` stays,
    # make `admin --audit-key` required inside `if __name__ == '__main__':`, make `ChildCfg.secret` required past `Omit<{id: string}>`,
    # add required field after nested `{ id: string }` on TS Config, add required param after `Box<...>` on onEvent, and comment out send!
    (repo / "api.py").write_text(
        "import argparse\n"
        "from pydantic import BaseModel, Field\n"
        "class OrderReq(BaseModel):\n    order_id: str\n    priority: int = Field(default=1)\n    amount: int = Field(gt=0)\n"
        "def fetch(url: str, *, timeout: int) -> str:\n    return url\n"
        "def connect(host: str, port: int = 443, /) -> str:\n    return host\n"
        "def cli():\n"
        "    p = argparse.ArgumentParser()\n"
        "    sub = p.add_subparsers(dest='cmd')\n"
        "    r = sub.add_parser('release')\n"
        "    hb = sub.add_parser('heartbeat')\n"
        "    hb.add_argument('--token', default=None)\n"
        "    rp = sub.add_parser('reap')\n"
        "    rp.add_argument('--stale-after', required=True)\n"
        "if __name__ == '__main__':\n"
        "    mp = argparse.ArgumentParser()\n"
        "    msub = mp.add_subparsers(dest='mcmd')\n"
        "    adm = msub.add_parser('admin')\n"
        "    adm.add_argument('--audit-key', required=True)\n",
        encoding="utf-8",
    )
    (repo / "sdk.ts").write_text(
        'const RX = /"/g;\n'
        "export interface Config {\n  meta: { id: string };\n  apiKey: string;\n}\n"
        "export interface ChildCfg extends Omit<{ id: string }, 'id'> {\n  secret: string;\n}\n"
        "export function onEvent<T, R = (item: T) => string>(cb: Box<(ev: string) => void, K = string>, authToken: string): void {}\n"
        "/*\nexport function send(): void {}\n*/\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "v2"], check=True, env=_clean_env())
    r_brk = subprocess.run(
        [sys.executable, "-B", str(BIN / "contract-diff.py"), "--repo", str(repo), "--base", "HEAD~1", "--fail-on-breaking", "--json"],
        env=_clean_env(),
        capture_output=True,
        text=True,
    )
    assert r_brk.returncode == 1
    brk_changes = [c for c in json.loads(r_brk.stdout)["changes"] if c["classification"] == "BREAKING"]
    kinds = {c["kind"] for c in brk_changes}
    syms = {c["symbol"] for c in brk_changes}
    for exp_k in (
        "class_removed",
        "required_field_added",
        "cli_flag_removed",
        "cli_flag_became_required",
        "param_moved_to_kwonly",
        "param_became_posonly",
        "ts_required_field_added",
        "ts_field_became_required",
        "ts_required_param_added",
        "ts_function_removed",
    ):
        assert exp_k in kinds, f"missing {exp_k} in {kinds}"
    assert "admin --audit-key" in syms, f"missing subcommand-scoped 'admin --audit-key' in {syms}"
    assert "ChildCfg.secret" in syms, f"missing 'ChildCfg.secret' in {syms}"
    assert "onEvent" in syms, f"missing 'onEvent' in {syms}"


# ---- 4. diff-mutants.py ------------------------------------------------------------------------------

def test_diff_mutants_noprefix_and_linked_worktree_git_isolation(tmp_path: pathlib.Path) -> None:
    primary = _init_git_repo(tmp_path / "primary")
    subprocess.run(["git", "-C", str(primary), "config", "diff.noprefix", "true"], check=True, env=_clean_env())
    (primary / "calc.py").write_text("def allow(x: int) -> bool:\n    return False\n", encoding="utf-8")
    (primary / "test_calc.py").write_text("from calc import allow\nassert allow(0) is False\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(primary), "add", "-A"], check=True, env=_clean_env())
    subprocess.run(["git", "-C", str(primary), "commit", "-q", "-m", "base"], check=True, env=_clean_env())

    wt = tmp_path / "linked-wt"
    subprocess.run(["git", "-C", str(primary), "worktree", "add", "-q", "-b", "sm/t1", str(wt), "main"], check=True, env=_clean_env())
    try:
        (wt / "calc.py").write_text("def allow(x: int) -> bool:\n    return x >= 10\n", encoding="utf-8")
        (wt / "test_calc.py").write_text(
            "import pathlib\nfrom calc import allow\n"
            "# Linked worktree .git pointer must be detached inside isolated mutant copy!\n"
            "assert not pathlib.Path('.git').exists()\n"
            "assert allow(10) is True\nassert allow(9) is False\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-am", "impl"], check=True, env=_clean_env())

        r = subprocess.run(
            [
                sys.executable,
                "-B",
                str(BIN / "diff-mutants.py"),
                "--repo",
                str(wt),
                "--base",
                "main",
                "--test-cmd",
                f"{sys.executable} -B test_calc.py",
                "--json",
            ],
            env=_clean_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        rep = json.loads(r.stdout)
        assert rep["baseline_passed"] is True
        assert rep["total_mutants"] >= 1
        assert rep["killed_count"] >= 1
        assert (wt / ".git").is_file(), "source linked worktree .git file must remain intact"
    finally:
        subprocess.run(["git", "-C", str(primary), "worktree", "remove", "--force", str(wt)], env=_clean_env(), capture_output=True)


# ---- 5. browser-guard.js + live-verify-guard.py ------------------------------------------------------

def test_live_verify_guard_adversarial_ips_redos_and_node_vm() -> None:
    guard_src = (BIN / "browser-guard.js").read_text(encoding="utf-8")
    assert "eval(" not in guard_src
    assert "new Function" not in guard_src
    assert "!localhostOnly" not in guard_src

    for bad_args in (
        ["--render-init-script", "--target-url", "https://example.com"],
        ["--render-init-script", "--allow-non-localhost", "--reason", "r", "--target-url", "http://[::]:8000"],
        ["--render-init-script", "--allow-non-localhost", "--reason", "r", "--target-url", "http://[::ffff:169.254.169.254]/"],
        ["--render-init-script", "--allow-non-localhost", "--reason", "r", "--target-url", "http://[fd00:ec2::254]/"],
        ["--render-init-script", "--allow-non-localhost", "--reason", "r", "--target-url", "http://2852039166/"],
        ["--render-init-script", "--allow-non-localhost", "--reason", "r", "--target-url", "http://169.254.169.%32%35%34/"],
        ["--render-init-script", "--allow-non-localhost", "--reason", "r", "--target-url", r"http://169.254.169.254\preview.example.com"],
        ["--render-init-script", "--allow-non-localhost", "--reason", "r", "--target-url", "http://169\u3002254\u3002169\u3002254/"],
        ["--render-init-script", "--target-url", "http://[::ffff:127.0.0.1]:3000/app"],
        ["--render-init-script", "--allow-read-post", "((a+))+$"],
        ["--render-init-script", "--allow-read-post", "(a|aa)+$"],
        ["--render-init-script", "--allow-read-post", "^/api/(v1/?|/v1)+$"],
        ["--render-init-script", "--allow-read-post", "^(ab?|b)+$"],
        ["--render-init-script", "--allow-read-post", "^((ab|cb?)(b?a))+$"],
        ["--render-init-script", "--allow-read-post", "^((?:ab?)?b)+$"],
        ["--render-init-script", "--allow-read-post", "^(?=(a+)+$)b"],
        ["--render-init-script", "--allow-read-post", "^((?=a))+$"],
        ["--render-init-script", "--allow-read-post", "(?>a+)$"],
        ["--render-init-script", "--allow-read-post", "^/api/a++$"],
        ["--render-init-script", "--allow-read-post", "^(a)(?(1)b|c)$"],
        ["--render-init-script", "--allow-read-post", "(?#comment)^/graphql$"],
        ["--render-init-script", "--allow-read-post", "^[]|/.*[a-z]"],
        ["--render-init-script", "--allow-read-post", "^[^]((a+))+]$"],
        ["--render-init-script", "--fault", '{"urlPattern":"^[^](?i)/api/flaky$]","status":503}'],
        ["--render-init-script", "--allow-read-post", "^a+a+a+a+a+a+a+a+a+a+a+a+b$"],
        ["--render-init-script", "--allow-read-post", "^.*a.*a.*a.*a.*a.*a.*a.*a.*a.*a.*a.*a$"],
        ["--render-init-script", "--allow-read-post", "^/api/.+/.+/.+/.+/.+/.+/.+/.+/.+/graphql$"],
        ["--render-init-script", "--allow-read-post", ".+(?=.+(?=.+(?=.+(?=.+(?=.+(?=.+(?=.+!)))))))"],
        ["--render-init-script", "--allow-read-post", "^a+(?=a+(?=a+(?=a+(?=a+(?=a+(?=a+(?=a+b)))))))$"],
        ["--render-init-script", "--allow-read-post", r"^(\a|a)+!$"],
        ["--render-init-script", "--allow-read-post", r"^(\N{HYPHEN-MINUS}|N\{HYPHEN-MINUS\})+!$"],
        ["--render-init-script", "--allow-read-post", r"^[\N{HYPHEN-MINUS}]$"],
        ["--render-init-script", "--allow-read-post", "^((a?)?b)+!$"],
    ):
        r_bad = subprocess.run(
            [sys.executable, "-B", str(BIN / "live-verify-guard.py"), *bad_args],
            env=_clean_env(),
            capture_output=True,
            text=True,
        )
        assert r_bad.returncode == 2, f"expected exit 2 for {bad_args}"

    # Legitimate IDN preview URL emits ASCII punycode matching WHATWG URL.origin
    r_idn = subprocess.run(
        [
            sys.executable,
            "-B",
            str(BIN / "live-verify-guard.py"),
            "--json",
            "--allow-non-localhost",
            "--reason",
            "idn preview",
            "--target-url",
            "https://b\u00fccher.example.test/app",
        ],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(r_idn.stdout)["config"]["allowOrigins"] == ["https://xn--bcher-kva.example.test"]

    # Run built-in selfcheck which executes Node VM tests across localhost_only=True AND preview mode!
    r_sc = subprocess.run(
        [sys.executable, "-B", str(BIN / "live-verify-guard.py"), "--selfcheck"],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "OK" in r_sc.stdout


# ---- 6. distill-lessons.py + os-sandbox.sh + claim-ledger.py -----------------------------------------

def test_distill_lessons_apfs_case_symlink_and_tmp_paths(tmp_path: pathlib.Path) -> None:
    repo = _init_git_repo(tmp_path / "dlrepo")
    revs = repo / "audit" / "reviews"
    revs.mkdir(parents=True)
    for idx in (1, 2):
        (revs / f"rev{idx}.json").write_text(
            json.dumps({
                "task_id": f"t-{idx}",
                "findings": [{"confidence": "CONFIRMED", "summary": "Missing O_NOFOLLOW and lstat symlink confinement check."}],
            }),
            encoding="utf-8",
        )

    # 1. Refuses case-variant BIN/LESSONS
    for bad_out in ("bin/lessons", "BIN/LESSONS", "BIN/LESSONS/sub"):
        r_refuse = subprocess.run(
            [sys.executable, "-B", str(BIN / "distill-lessons.py"), "--repo", str(repo), "--propose", "--out-dir", bad_out],
            env=_clean_env(),
            capture_output=True,
            text=True,
        )
        assert r_refuse.returncode == 2, f"expected refusal for --out-dir {bad_out}"

    # 2. Refuses symlink inside repo even when an existing subdirectory sits beneath it (`sym_dir/existing_sub/drafts`)
    outside = tmp_path / "outside"
    (outside / "existing_sub").mkdir(parents=True)
    (repo / "sym_dir").symlink_to(outside)
    r_sym = subprocess.run(
        [sys.executable, "-B", str(BIN / "distill-lessons.py"), "--repo", str(repo), "--propose", "--out-dir", "sym_dir/existing_sub/drafts"],
        env=_clean_env(),
        capture_output=True,
        text=True,
    )
    assert r_sym.returncode == 2

    # 3. Succeeds cleanly on /tmp/... (OS root symlink on macOS) and mints cleanly
    tmp_stage = pathlib.Path(f"/tmp/sm-pytest-drafts-{os.getpid()}")
    try:
        r_ok = subprocess.run(
            [sys.executable, "-B", str(BIN / "distill-lessons.py"), "--repo", str(repo), "--propose", "--out-dir", str(tmp_stage), "--json"],
            env=_clean_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        doc = json.loads(r_ok.stdout)
        staged_file = doc["candidates"][0]["staged_path"]
        lessons_store = repo / "custom-lessons"
        for cat in ("debugging", "testing", "workflow"):
            (lessons_store / cat).mkdir(parents=True)
        r_mint = subprocess.run(
            [sys.executable, "-B", str(BIN / "lesson-lookup.py"), "mint", "--file", staged_file],
            cwd=str(repo),
            env=_clean_env(SM_LESSONS_DIR=str(lessons_store)),
            capture_output=True,
            text=True,
        )
        assert r_mint.returncode == 0, (r_mint.stdout, r_mint.stderr)
    finally:
        shutil.rmtree(str(tmp_stage), ignore_errors=True)


def test_os_sandbox_primary_git_commit_profile_and_doctor_json(tmp_path: pathlib.Path) -> None:
    repo = _init_git_repo(tmp_path / "prim")
    (repo / "f.txt").write_text("1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=_clean_env())
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=_clean_env())
    (repo / ".git" / "config.worktree").write_text("# test wt config\n", encoding="utf-8")

    # Primary checkout WITH --allow-git-commit MUST NOT blanket-deny WT_DOT_GIT while STILL denying GIT_HOOKS_DIR & GIT_PRIV_CONFIG_WT!
    r_dry = subprocess.run(
        [str(BIN / "os-sandbox.sh"), "--worktree", str(repo), "--allow-git-commit", "--dry-run", "--", "/usr/bin/true"],
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    if "BACKEND: darwin-seatbelt" in r_dry.stdout:
        assert '(subpath (param "WT_DOT_GIT"))' not in r_dry.stdout
        assert "GIT_HOOKS_DIR" in r_dry.stdout
        assert "GIT_PRIV_CONFIG_WT" in r_dry.stdout
    elif "BACKEND: linux-bwrap" in r_dry.stdout:
        arg_lines = [ln[5:] for ln in r_dry.stdout.splitlines() if ln.startswith("ARG: ")]
        bind_pairs = [
            (arg_lines[i], arg_lines[i + 1])
            for i in range(len(arg_lines) - 1)
            if arg_lines[i] in ("--bind", "--ro-bind")
        ]
        git_dir_s = str((repo / ".git").resolve())
        assert ("--bind", git_dir_s) in bind_pairs
        assert ("--ro-bind", git_dir_s) not in bind_pairs
        assert ("--ro-bind", f"{git_dir_s}/hooks") in bind_pairs
        assert ("--ro-bind", f"{git_dir_s}/config") in bind_pairs
        assert ("--ro-bind", f"{git_dir_s}/config.worktree") in bind_pairs
        assert bind_pairs.count(("--ro-bind", f"{git_dir_s}/hooks")) == 1
    else:
        raise AssertionError(f"unexpected os-sandbox --dry-run backend output: {r_dry.stdout}")

    # doctor.sh --json: SM_OS_SANDBOX=0 emits zero os-sandbox rows; SM_OS_SANDBOX=1 emits exactly one row; invalid exits 2
    r_off = subprocess.run([str(BIN / "doctor.sh"), "--json"], env=_clean_env(SM_OS_SANDBOX="0"), capture_output=True, text=True, check=True)
    assert not any("os-sandbox" in str(item) for item in json.loads(r_off.stdout))

    r_on = subprocess.run([str(BIN / "doctor.sh"), "--json"], env=_clean_env(SM_OS_SANDBOX="1"), capture_output=True, text=True, check=True)
    os_rows = [item for item in json.loads(r_on.stdout) if "os-sandbox" in str(item)]
    assert len(os_rows) == 1

    r_bad = subprocess.run([str(BIN / "doctor.sh"), "--json"], env=_clean_env(SM_OS_SANDBOX="invalid"), capture_output=True, text=True)
    assert r_bad.returncode == 2


def test_claim_ledger_intents_path_normalization_heartbeat_and_reap(tmp_path: pathlib.Path) -> None:
    ledger = tmp_path / "claims.jsonl"
    env = _clean_env(SM_CLAIM_LEDGER=str(ledger))

    # Rejects path:../etc/passwd traversal
    r_trav = subprocess.run(
        [sys.executable, "-B", str(BIN / "claim-ledger.py"), "claim", "--task-id", "t-bad", "--owner", "sup-a", "--intents", "path:../etc/passwd:modify"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_trav.returncode == 2

    # Trailing slash on `path:src/auth/` and leading slash `/src/auth` MUST collide with `src/auth/jwt.py`!
    c1 = subprocess.run(
        [sys.executable, "-B", str(BIN / "claim-ledger.py"), "claim", "--task-id", "t-one", "--owner", "sup-a", "--scope", "path:src/auth/=modify"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    tok1 = c1.stdout.split("token=")[1].strip()

    c2 = subprocess.run(
        [sys.executable, "-B", str(BIN / "claim-ledger.py"), "claim", "--task-id", "t-two", "--owner", "sup-b", "--intents", "/src/auth/jwt.py:modify"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert c2.returncode == 0
    assert "token=" in c2.stdout
    assert "WARNING: advisory intent collision" in c2.stderr

    cf = subprocess.run(
        [sys.executable, "-B", str(BIN / "claim-ledger.py"), "conflicts", "--intents", "src/auth/session.py:replace"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert cf.returncode == 1
    assert '"task_id": "t-one"' in cf.stdout

    hb = subprocess.run(
        [sys.executable, "-B", str(BIN / "claim-ledger.py"), "heartbeat", "--task-id", "t-one", "--owner", "sup-a", "--token", tok1],
        env=env,
        capture_output=True,
        text=True,
    )
    assert hb.returncode == 0

    # Non-ASCII --token on release and heartbeat must fail cleanly without TypeError traceback!
    for subcmd in ("release", "heartbeat"):
        r_nonascii = subprocess.run(
            [sys.executable, "-B", str(BIN / "claim-ledger.py"), subcmd, "--task-id", "t-one", "--owner", "sup-a", "--token", "\u00e9"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert r_nonascii.returncode == 1
        assert "Traceback" not in r_nonascii.stderr

    # Fresh claims -> reap exits 0
    rp_clean = subprocess.run(
        [sys.executable, "-B", str(BIN / "claim-ledger.py"), "reap", "--stale-after", "10m"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert rp_clean.returncode == 0

    # Corrupt ledger -> BOTH plain `reap` and `reap --json` exit 3 UNKNOWN!
    bad_ledger = tmp_path / "corrupt.jsonl"
    bad_ledger.write_text("{corrupt\n", encoding="utf-8")
    for extra in ([], ["--json"]):
        rp_bad = subprocess.run(
            [sys.executable, "-B", str(BIN / "claim-ledger.py"), "reap", "--stale-after", "10m", *extra],
            env=_clean_env(SM_CLAIM_LEDGER=str(bad_ledger)),
            capture_output=True,
            text=True,
        )
        assert rp_bad.returncode == 3, (extra, rp_bad.stdout, rp_bad.stderr)
        assert "UNKNOWN" in rp_bad.stderr

    # `claim-ledger.py selfcheck` (and `--selfcheck`) from a non-git CWD with/without SM_TEAM_MODE=1 must exit 0!
    non_git_dir = tmp_path / "outside-git"
    non_git_dir.mkdir()
    for extra_env, flag in (({}, "selfcheck"), ({"SM_TEAM_MODE": "1"}, "--selfcheck")):
        sc_env = _clean_env(GIT_CEILING_DIRECTORIES=str(tmp_path.parent), **extra_env)
        sc_env.pop("SM_CLAIM_LEDGER", None)
        sc_env.pop("SM_LOOP_STATE", None)
        r_sc = subprocess.run(
            [sys.executable, "-B", str(BIN / "claim-ledger.py"), flag],
            cwd=str(non_git_dir),
            env=sc_env,
            capture_output=True,
            text=True,
        )
        assert r_sc.returncode == 0 and "ok" in r_sc.stdout, (flag, extra_env, r_sc.stdout, r_sc.stderr)
