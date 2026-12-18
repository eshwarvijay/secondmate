import os
import pathlib
import re
import stat
import subprocess
import pytest
import yaml
from conftest import ROOT

WF = ROOT.joinpath(".github", "workflows", "reusable-review.yml")
wf = yaml.safe_load(WF.read_text())
STEPS = wf["jobs"]["review"]["steps"]
NAMES = [s.get("name") for s in STEPS]
ISO, VERIFY, CLEAN = "Isolate gcloud configuration", "Verify gcloud identity", "Clean up gcloud configuration and credential files"
SM_GCLOUD, VERIFY_SH = ROOT / "bin" / "sm-gcloud", ROOT / "bin" / "verify-gcloud-identity.sh"
AMBIENT = ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", "CLOUDSDK_CORE_ACCOUNT", "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE",
           "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT", "CLOUDSDK_ACTIVE_CONFIG_NAME")
FAKE_TOKEN = "ya29.FAKE-SECRET-TOKEN"


def step(name): return STEPS[NAMES.index(name)]


def run_script(text, env, cwd):
    base = {"PATH": os.environ["PATH"], "HOME": str(cwd)}
    return subprocess.run(["bash", "-c", text], env={**base, **env}, cwd=cwd, capture_output=True, text=True)


def priv(tmp_path, name="cfg"):
    d = tmp_path.resolve() / name; d.mkdir(exist_ok=True); d.chmod(0o700)
    return d


def shim(tmp_path, body):
    d = tmp_path / "shimbin"; d.mkdir(exist_ok=True)
    p = d / "gcloud"; p.write_text("#!/usr/bin/env bash\n" + body); p.chmod(0o755)
    return {"PATH": f"{d}:{os.environ['PATH']}"}


# ---- isolate step -------------------------------------------------------------------------------

def test_isolate_step_order_and_text():
    i = NAMES.index(ISO)
    assert [s.get("uses", "").split("@")[0] for s in STEPS[:i]] == ["actions/checkout", ""] and NAMES[1] == "Fetch pinned Secondmate tools" and i == 2
    assert NAMES.index(VERIFY) == i + 1
    run = step(ISO)["run"]
    assert "umask 077" in run and "mktemp -d" in run and "CLOUDSDK_CONFIG=$dir" in run and ">> \"$GITHUB_ENV\"" in run
    assert "$RUNNER_TEMP/secondmate-gcloud-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}" in run
    assert "CLOUDSDK_CONFIG" not in (wf["jobs"]["review"].get("env") or {})


def test_isolate_script_really_creates_private_dir(tmp_path):
    env_file, tmp = tmp_path / "ghenv", tmp_path / "tmp"; tmp.mkdir()
    tmp = tmp.resolve()
    env = {"GITHUB_ENV": str(env_file), "RUNNER_TEMP": str(tmp), "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "3"}
    dirs = []
    for _ in range(2):   # same run id/attempt twice (a re-run): different unpredictable dirs
        r = run_script(step(ISO)["run"], env, tmp_path)
        assert r.returncode == 0, r.stderr
        d = pathlib.Path(env_file.read_text().splitlines()[-1].split("=", 1)[1])
        assert d.parent == tmp and re.fullmatch(r"secondmate-gcloud-42-3-[A-Za-z0-9]{6}", d.name), d
        assert stat.S_IMODE(d.stat().st_mode) == 0o700 and list(d.iterdir()) == [] and not d.is_symlink()
        dirs.append(d)
    assert dirs[0] != dirs[1] and len(env_file.read_text().splitlines()) == 2


# ---- ordering ------------------------------------------------------------------------------------

def test_every_gcloud_or_secret_step_is_after_isolate_and_verify():
    v = NAMES.index(VERIFY)
    users = [n for n, s in zip(NAMES, STEPS) if re.search(r"gcloud|run-supervised-review\.sh", yaml.safe_dump(s)) and n not in (ISO, VERIFY, CLEAN)]
    assert {"Read PR identity and Jira requirements", "Run checker or attest covered work", "Post pass comment to Jira"} <= set(users)
    assert all(NAMES.index(n) > v for n in users), users


# ---- cleanup -------------------------------------------------------------------------------------

def test_cleanup_step_is_last_and_always():
    assert NAMES[-1] == CLEAN and step(CLEAN)["if"] == "always()"
    run = step(CLEAN)["run"]
    assert "rm -rf" in run and "secondmate-bedrock-credentials" in run and "secondmate-gcloud-" in run and "exit 0" in run


def test_cleanup_script_removes_own_dir_and_credentials_but_refuses_outside_path(tmp_path):
    tmp_path = tmp_path.resolve()
    tmp, outside = tmp_path / "tmp", tmp_path / "outside" / "secondmate-gcloud-1-1"
    cfg = tmp / "secondmate-gcloud-1-1"; cfg.mkdir(parents=True); (cfg / "creds.db").write_text("x")
    outside.mkdir(parents=True); (outside / "keep").write_text("x")
    cred = tmp / "secondmate-bedrock-credentials"; cred.write_text("secret")
    # sibling dir whose path merely contains the prefix further down must not be removed either
    sneaky = tmp / "x" / ".." / "other"; (tmp / "x").mkdir(); (tmp / "other").mkdir()
    env = {"RUNNER_TEMP": str(tmp), "CLOUDSDK_CONFIG": str(cfg)}
    assert run_script(step(CLEAN)["run"], env, tmp_path).returncode == 0
    assert not cfg.exists() and not cred.exists()
    cred.write_text("secret")
    for bad in (outside, sneaky, tmp / "other"):
        assert run_script(step(CLEAN)["run"], {"RUNNER_TEMP": str(tmp), "CLOUDSDK_CONFIG": str(bad)}, tmp_path).returncode == 0
        assert bad.exists(), bad
    assert (outside / "keep").exists() and not cred.exists()


def test_cleanup_revokes_inside_isolated_config_only(tmp_path):
    tmp_path = tmp_path.resolve()
    tmp = tmp_path / "tmp"; cfg = tmp / "secondmate-gcloud-9-1"; cfg.mkdir(parents=True); cfg.chmod(0o700)
    log = tmp_path / "log"
    env = {**shim(tmp_path, f'echo "$CLOUDSDK_CONFIG $*" >> {log}\n'), "SM_TOOLS_DIR": str(ROOT)}
    assert run_script(step(CLEAN)["run"], {**env, "RUNNER_TEMP": str(tmp), "CLOUDSDK_CONFIG": str(cfg)}, tmp_path).returncode == 0
    assert log.read_text() == f"{cfg} auth revoke --all\n" and not cfg.exists()


# ---- wrapper -------------------------------------------------------------------------------------

def test_wrapper_source_unsets_ambient_credentials():
    src = SM_GCLOUD.read_text()
    assert "set -euo pipefail" in src and os.access(SM_GCLOUD, os.X_OK)
    assert "exec env" in src and all(f"-u {v}" in src for v in AMBIENT)


def test_wrapper_strips_ambient_env_and_keeps_config(tmp_path):
    cfg = priv(tmp_path); (cfg / ".sm-identity-verified").touch()
    out = tmp_path / "env.txt"
    env = {**shim(tmp_path, f"env > {out}\n"), "CLOUDSDK_CONFIG": str(cfg), **{v: "leak" for v in AMBIENT}}
    r = subprocess.run([str(SM_GCLOUD), "projects", "list"], env={**env, "HOME": str(tmp_path)}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    dumped = out.read_text()
    assert all(f"{v}=" not in dumped for v in AMBIENT) and f"CLOUDSDK_CONFIG={cfg}" in dumped


def test_wrapper_fails_closed(tmp_path):
    cfg = priv(tmp_path)
    ran = tmp_path / "ran"
    base = {**shim(tmp_path, f"touch {ran}\n"), "HOME": str(tmp_path)}
    def call(extra): return subprocess.run([str(SM_GCLOUD), "x"], env={**base, **extra}, capture_output=True, text=True)
    for extra in ({}, {"CLOUDSDK_CONFIG": ""}, {"CLOUDSDK_CONFIG": str(tmp_path / "missing")}, {"CLOUDSDK_CONFIG": str(cfg)}):
        assert call(extra).returncode != 0, extra   # unset / empty / nonexistent / no verified marker
    assert not ran.exists()
    assert call({"CLOUDSDK_CONFIG": str(cfg), "SM_GCLOUD_PREVERIFY": "1"}).returncode == 0 and ran.exists()


# ---- verify script -------------------------------------------------------------------------------

def verify(tmp_path, account, expected, auth_list=None):
    cfg = priv(tmp_path)
    al = auth_list if auth_list is not None else ""
    body = ('case "$*" in\n  "config get-value account") echo "' + account + '" ;;\n  "auth list --format=value(account)") echo "' + al + '" ;;\n'
            f'  *) echo {FAKE_TOKEN} ;;\nesac\n')
    env = {**shim(tmp_path, body), "HOME": str(tmp_path), "CLOUDSDK_CONFIG": str(cfg)}
    if expected is not None: env["EXPECTED_GCLOUD_ACCOUNT"] = expected
    return subprocess.run([str(VERIFY_SH)], env=env, capture_output=True, text=True), cfg / ".sm-identity-verified"


def test_verify_match_passes_and_writes_marker(tmp_path):
    r, marker = verify(tmp_path, "  a@x.iam  ", "a@x.iam")
    assert r.returncode == 0 and "gcloud account: a@x.iam" in r.stdout and marker.exists()
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600 and FAKE_TOKEN not in r.stdout + r.stderr


def test_verify_mismatch_fails_without_marker_or_secrets(tmp_path):
    r, marker = verify(tmp_path, "bad@x.iam", "a@x.iam")
    assert r.returncode != 0 and not marker.exists()
    assert "expected 'a@x.iam' but gcloud reports 'bad@x.iam'" in r.stderr and FAKE_TOKEN not in r.stdout + r.stderr


def test_verify_without_expected_skips_but_prints_account(tmp_path):
    for exp in (None, ""):
        r, marker = verify(tmp_path, "any@x.iam", exp)
        assert r.returncode == 0 and "gcloud account: any@x.iam" in r.stdout and "skipped" in r.stdout and marker.exists()


def test_verify_empty_actual_fails_when_expected_set_but_not_otherwise(tmp_path):
    r, marker = verify(tmp_path, "", "a@x.iam")
    assert r.returncode != 0 and not marker.exists() and "reports ''" in r.stderr
    r, _ = verify(tmp_path, "", "")
    assert r.returncode == 0 and "(none reported)" in r.stdout


def test_verify_falls_back_to_auth_list(tmp_path):
    r, marker = verify(tmp_path, "(unset)", "a@x.iam", auth_list="a@x.iam")
    assert r.returncode == 0 and marker.exists() and "gcloud account: a@x.iam" in r.stdout


# ---- no stray gcloud ----------------------------------------------------------------------------

CMD = re.compile(r"(?:^|[;&|(`]|\$\()\s*gcloud\s")


def test_no_gcloud_invocation_outside_wrapper_and_verify():
    files = [p for p in [*ROOT.joinpath(".github", "workflows").glob("*.yml"), *ROOT.joinpath("bin").iterdir()]
             if p.is_file() and p not in (SM_GCLOUD, VERIFY_SH)]
    bad = []
    for p in files:
        try: text = p.read_text()
        except UnicodeDecodeError: continue
        bad += [(p.name, n, l.strip()) for n, l in enumerate(text.splitlines(), 1) if not l.lstrip().startswith("#") and CMD.search(l)]
    assert not bad, bad
    assert '"$SM_TOOLS_DIR/bin/sm-gcloud"' in WF.read_text() and '"$here/sm-gcloud"' in ROOT.joinpath("bin", "run-supervised-review.sh").read_text()


def test_every_sm_gcloud_call_in_workflow_is_after_verify():
    v = NAMES.index(VERIFY)
    hits = [n for n, s in zip(NAMES, STEPS) if "sm-gcloud" in s.get("run", "")]
    assert hits and all(NAMES.index(n) > v for n in hits if n != CLEAN), hits


def test_supervised_review_requires_isolated_config_and_keeps_trap_before_file():
    src = ROOT.joinpath("bin", "run-supervised-review.sh").read_text()
    assert '"${CLOUDSDK_CONFIG:?}"' in src
    assert src.index("trap 'rm -f \"$credentials\"' EXIT") < src.index("umask 077") < src.index('> "$credentials"')


# ---- input ---------------------------------------------------------------------------------------

def test_expected_account_input_reaches_verify_only_via_env():
    i = wf[True]["workflow_call"]["inputs"]["expected-gcloud-account"]
    assert i["type"] == "string" and i["default"] == "" and i["required"] is False
    s = step(VERIFY)
    assert s["env"]["EXPECTED_GCLOUD_ACCOUNT"] == "${{ inputs.expected-gcloud-account }}"
    assert not any("inputs.expected-gcloud-account" in st.get("run", "") for st in STEPS)


# ---- config-dir substitution (symlink / mode / relative / parent symlink / marker symlink) ----------

def call_wrapper(tmp_path, cfg, preverify=False, tool=SM_GCLOUD, extra=None):
    env = {**shim(tmp_path, "echo REAL-GCLOUD-RAN\n"), "HOME": str(tmp_path), "CLOUDSDK_CONFIG": str(cfg), **(extra or {})}
    if preverify: env["SM_GCLOUD_PREVERIFY"] = "1"
    return subprocess.run([str(tool), "x"], env=env, capture_output=True, text=True, cwd=tmp_path)


def test_symlinked_config_is_refused_everywhere_and_target_never_written(tmp_path):
    real = priv(tmp_path, "foreign"); (real / ".sm-identity-verified").touch()
    link = tmp_path.resolve() / "link"; link.symlink_to(real)
    for pre in (False, True):
        r = call_wrapper(tmp_path, link, preverify=pre)
        assert r.returncode != 0 and "REAL-GCLOUD-RAN" not in r.stdout, pre
    (real / ".sm-identity-verified").unlink()
    r = subprocess.run([str(VERIFY_SH)], env={**shim(tmp_path, "echo acct@x\n"), "HOME": str(tmp_path), "CLOUDSDK_CONFIG": str(link)}, capture_output=True, text=True)
    assert r.returncode != 0 and list(real.iterdir()) == []


def test_verify_refuses_if_dir_is_swapped_before_marker_write(tmp_path):
    cfg = priv(tmp_path); real = priv(tmp_path, "foreign")
    swap = f'rm -rf "{cfg}"; ln -s "{real}" "{cfg}"; echo a@x\n'   # the fake gcloud swaps the dir mid-run
    r = subprocess.run([str(VERIFY_SH)], env={**shim(tmp_path, swap), "HOME": str(tmp_path), "CLOUDSDK_CONFIG": str(cfg)}, capture_output=True, text=True)
    assert r.returncode != 0 and list(real.iterdir()) == []


def test_bad_config_dirs_are_refused(tmp_path):
    t = tmp_path.resolve()
    open_dir = t / "open"; open_dir.mkdir(); open_dir.chmod(0o755)
    (t / "real").mkdir(); (t / "real" / "sub").mkdir(); (t / "real" / "sub").chmod(0o700); (t / "plink").symlink_to(t / "real")
    for bad in (open_dir, t / "plink" / "sub", "relative/dir", str(priv(tmp_path)) + "/", t / "missing"):
        for pre in (False, True):
            r = call_wrapper(tmp_path, bad, preverify=pre)
            assert r.returncode != 0 and "REAL-GCLOUD-RAN" not in r.stdout, (bad, pre)
    assert call_wrapper(tmp_path, priv(tmp_path), preverify=True).returncode == 0   # control: a good dir passes


def test_symlinked_marker_is_refused(tmp_path):
    cfg = priv(tmp_path); target = tmp_path / "t"; target.write_text("")
    (cfg / ".sm-identity-verified").symlink_to(target)
    assert call_wrapper(tmp_path, cfg).returncode != 0
    assert call_wrapper(tmp_path, cfg, preverify=True).returncode == 0   # preverify never needs the marker
    r = subprocess.run([str(VERIFY_SH)], env={**shim(tmp_path, "echo a@x\n"), "HOME": str(tmp_path), "CLOUDSDK_CONFIG": str(cfg)}, capture_output=True, text=True)
    assert r.returncode == 0 and not (cfg / ".sm-identity-verified").is_symlink() and target.read_text() == ""   # verify replaced the link, not the target


def test_cleanup_does_not_follow_symlink(tmp_path):
    t = tmp_path.resolve(); tmp = t / "tmp"; tmp.mkdir()
    target = t / "foreign"; target.mkdir(); (target / "keep").write_text("x")
    link = tmp / "secondmate-gcloud-5-1-abcdef"; link.symlink_to(target)
    log = t / "log"
    env = {**shim(tmp_path, f"echo called >> {log}\n"), "SM_TOOLS_DIR": str(ROOT)}
    assert run_script(step(CLEAN)["run"], {**env, "RUNNER_TEMP": str(tmp), "CLOUDSDK_CONFIG": str(link)}, t).returncode == 0
    assert not link.is_symlink() and (target / "keep").exists() and not log.exists()


def test_cleanup_revalidates_after_revoke_and_keeps_a_swapped_dir(tmp_path):
    t = tmp_path.resolve(); tmp = t / "tmp"; tmp.mkdir()
    cfg = tmp / "secondmate-gcloud-6-1-abcdef"; cfg.mkdir(); cfg.chmod(0o700)
    # Keep the original inode alive: remove+mkdir may reuse it immediately on
    # Linux, which would not actually exercise the changed-identity guard.
    old_cfg = tmp / "before-revoke"
    swap = f'if [ "$1 $2" = "auth revoke" ]; then mv -- "{cfg}" "{old_cfg}"; mkdir -m 700 "{cfg}"; echo x > "{cfg}/foreign"; fi\n'
    r = run_script(step(CLEAN)["run"], {**shim(tmp_path, swap), "SM_TOOLS_DIR": str(ROOT), "RUNNER_TEMP": str(tmp), "CLOUDSDK_CONFIG": str(cfg)}, t)
    assert r.returncode == 0 and (cfg / "foreign").exists() and "::warning::" in r.stdout and "not deleting" in r.stdout
    assert old_cfg.is_dir() and cfg.stat().st_ino != old_cfg.stat().st_ino
