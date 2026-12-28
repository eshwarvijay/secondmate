"""Tests for opt-in SM_FUNES_MEMORY=1 doctor integration, install-funes.sh, install-trufflehog.sh, and sync-memory.sh."""
import hashlib
import io
import json
import os
import pathlib
import platform
import stat
import subprocess
import tarfile

import pytest
from conftest import ROOT

BIN = ROOT / "bin"
SYS_OS = platform.system()
SYS_ARCH = platform.machine()

FUNES_ASSET = {
    ("Linux", "x86_64"): "funes-x86_64-linux",
    ("Linux", "amd64"): "funes-x86_64-linux",
    ("Linux", "aarch64"): "funes-aarch64-linux",
    ("Linux", "arm64"): "funes-aarch64-linux",
    ("Darwin", "arm64"): "funes-arm64-apple-darwin",
    ("Darwin", "aarch64"): "funes-arm64-apple-darwin",
}.get((SYS_OS, SYS_ARCH))

TH_OS = {"Linux": "linux", "Darwin": "darwin"}.get(SYS_OS)
TH_ARCH = {"x86_64": "amd64", "AMD64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(SYS_ARCH)


def sh(args, env=None, cwd=None):
    if env is None:
        run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    elif "PATH" in env and "SM_SECONDMATE_MARKETPLACE_DIR" in env:
        # Complete clean environment from _clean_doctor_env — never re-merge ambient os.environ SM_* vars.
        run_env = dict(env)
    else:
        run_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **env}
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, env=run_env, cwd=cwd)


def _clean_doctor_env(tmp_path, path_dir, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SM_")}
    env.update(
        PATH=f"{path_dir}:/usr/bin:/bin",
        SM_SECONDMATE_MARKETPLACE_DIR=str(tmp_path / "no-marketplace"),
        SM_INSTALLED_PLUGINS_JSON=str(tmp_path / "no-installed.json"),
        SM_DOCTOR_LOCK_DIR=str(tmp_path / "lock"),
        SM_FUNES_INSTALL_DIR=str(tmp_path / "install-bin"),
        PYTHONDONTWRITEBYTECODE="1",
    )
    env.update(extra)
    return env


def _write_exec(path: pathlib.Path, body: str):
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def test_doctor_leaves_legacy_setups_untouched_by_default(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("git", "gh", "pi"):
        _write_exec(fake_bin / tool, "#!/bin/sh\nexit 0\n")

    for val in (None, "", "0"):
        extra = {} if val is None else {"SM_FUNES_MEMORY": val}
        r = sh([BIN / "doctor.sh", "--json"], env=_clean_doctor_env(tmp_path, fake_bin, **extra))
        assert r.returncode == 0, r.stderr
        rows = json.loads(r.stdout)
        names = [x["name"] for x in rows]
        assert not any("funes" in n.lower() or "trufflehog" in n.lower() for n in names), names


def test_doctor_fails_closed_on_invalid_sm_funes_memory(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    r = sh([BIN / "doctor.sh", "--json"], env=_clean_doctor_env(tmp_path, fake_bin, SM_FUNES_MEMORY="yes"))
    assert r.returncode == 2 and "invalid SM_FUNES_MEMORY" in r.stderr


def test_doctor_funes_memory_detects_missing_upstream_and_gcs_fork(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("git", "gh", "pi"):
        _write_exec(fake_bin / tool, "#!/bin/sh\nexit 0\n")

    # 1. Both missing under SM_FUNES_MEMORY=1 -> MISSING with quoted installer fix commands.
    r = sh([BIN / "doctor.sh", "--json"], env=_clean_doctor_env(tmp_path, fake_bin, SM_FUNES_MEMORY="1"))
    assert r.returncode == 0, r.stderr
    rows = {x["name"]: x for x in json.loads(r.stdout)}
    assert rows["funes (GCS-enabled memory CLI)"]["status"] == "MISSING"
    assert "install-funes.sh" in rows["funes (GCS-enabled memory CLI)"]["fix"]
    assert rows["trufflehog (funes push secret gate)"]["status"] == "MISSING"
    assert "install-trufflehog.sh" in rows["trufflehog (funes push secret gate)"]["fix"]

    # 2. Upstream funes (rejects `funes config --help`) still reports MISSING (never STALE).
    _write_exec(fake_bin / "funes", '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "funes 1.15.0"; exit 0; fi\nexit 2\n')
    r = sh([BIN / "doctor.sh", "--json"], env=_clean_doctor_env(tmp_path, fake_bin, SM_FUNES_MEMORY="1"))
    assert r.returncode == 0, r.stderr
    rows = {x["name"]: x for x in json.loads(r.stdout)}
    assert rows["funes (GCS-enabled memory CLI)"]["status"] == "MISSING"

    # 3. GCS-fork funes + trufflehog present -> both OK.
    _write_exec(fake_bin / "funes", '#!/bin/sh\nif [ "$1" = "config" ] && [ "$2" = "--help" ]; then exit 0; fi\nexit 0\n')
    _write_exec(fake_bin / "trufflehog", '#!/bin/sh\necho "trufflehog 3.101.0"\n')
    r = sh([BIN / "doctor.sh", "--json"], env=_clean_doctor_env(tmp_path, fake_bin, SM_FUNES_MEMORY="1"))
    assert r.returncode == 0, r.stderr
    rows = {x["name"]: x for x in json.loads(r.stdout)}
    assert rows["funes (GCS-enabled memory CLI)"]["status"] == "OK"
    assert rows["trufflehog (funes push secret gate)"]["status"] == "OK"


def test_doctor_rejects_injection_in_funes_env_vars(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for bad_ver in ("1.16.0;touch /tmp/pwn", "1.16.0\n;touch /tmp/pwn"):
        r = sh(
            [BIN / "doctor.sh", "--json"],
            env=_clean_doctor_env(tmp_path, fake_bin, SM_FUNES_MEMORY="1", SM_FUNES_VERSION=bad_ver),
        )
        assert r.returncode == 2 and "invalid SM_FUNES_VERSION" in r.stderr, (bad_ver, r.returncode, r.stderr)

    r_th = sh(
        [BIN / "doctor.sh", "--json"],
        env=_clean_doctor_env(tmp_path, fake_bin, SM_FUNES_MEMORY="1", SM_TRUFFLEHOG_VERSION="3.101.0\n;id"),
    )
    assert r_th.returncode == 2 and "invalid SM_TRUFFLEHOG_VERSION" in r_th.stderr

    r2 = sh(
        [BIN / "doctor.sh", "--json"],
        env=_clean_doctor_env(tmp_path, fake_bin, SM_FUNES_MEMORY="1", SM_FUNES_INSTALL_DIR="/tmp/a|b"),
    )
    assert r2.returncode == 2 and "invalid SM_FUNES_INSTALL_DIR" in r2.stderr

    # install-funes.sh and install-trufflehog.sh also reject newline-injected versions & traversal SM_FUNES_REPO.
    assert sh([BIN / "install-funes.sh", "--version", "1.16.0\n../evil", "--pins-dir", tmp_path, "--install-dir", tmp_path / "d"]).returncode == 2
    assert sh([BIN / "install-funes.sh", "--version", "1.16.0", "--pins-dir", tmp_path, "--install-dir", tmp_path / "d"], env={"SM_FUNES_REPO": "../.."}).returncode == 2
    assert sh([BIN / "install-trufflehog.sh", "--version", "3.101.0\n../evil", "--pins-dir", tmp_path, "--install-dir", tmp_path / "d"]).returncode == 2
    assert sh([BIN / "install-funes.sh", "--version"]).returncode == 2
    assert sh([BIN / "install-trufflehog.sh", "--version"]).returncode == 2


def test_doctor_warns_on_path_shadowing_and_propagates_heal_failure(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("git", "gh", "pi", "herdr"):
        _write_exec(fake_bin / tool, "#!/bin/sh\nexit 0\n")
    _write_exec(fake_bin / "trufflehog", '#!/bin/sh\necho "trufflehog 3.101.0"\n')
    # Upstream non-GCS funes earlier on PATH shadows our GCS funes in install_dir.
    _write_exec(fake_bin / "funes", '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "funes 1.15.0"; exit 0; fi\nexit 2\n')
    install_dir = tmp_path / "install-bin"
    install_dir.mkdir()
    _write_exec(install_dir / "funes", '#!/bin/sh\nif [ "$1" = "config" ] && [ "$2" = "--help" ]; then exit 0; fi\nexit 0\n')

    r = sh([BIN / "doctor.sh"], env=_clean_doctor_env(tmp_path, fake_bin, SM_FUNES_MEMORY="1"))
    assert "shadows" in r.stdout and "WARNING:" in r.stdout, r.stdout

    # --heal --yes with an unpinned version must propagate non-zero exit status (never swallow exit 2).
    r_heal = sh(
        [BIN / "doctor.sh", "--heal", "--yes"],
        env=_clean_doctor_env(tmp_path, fake_bin, SM_FUNES_MEMORY="1", SM_FUNES_VERSION="99.99.99"),
    )
    assert r_heal.returncode != 0, (r_heal.returncode, r_heal.stdout, r_heal.stderr)


@pytest.mark.skipif(FUNES_ASSET is None, reason="unsupported platform for funes prebuilt")
def test_install_funes_never_executes_tampered_binary(tmp_path):
    marker = tmp_path / "pwned"
    evil = tmp_path / "evil-funes"
    _write_exec(evil, f"#!/bin/sh\ntouch '{marker}'\necho 'funes 9.9.9'\n")
    pins = tmp_path / "pins"
    pins.mkdir()
    pins.joinpath("funes-9.9.9.sha256").write_text(f"{'0' * 64}  {FUNES_ASSET}\n", encoding="utf-8")
    dest = tmp_path / "dest"
    r = sh([BIN / "install-funes.sh", "--version", "9.9.9", "--pins-dir", pins, "--install-dir", dest, "--binary", evil])
    assert r.returncode == 2 and "sha256 mismatch" in r.stderr
    assert not marker.exists() and not dest.exists()


@pytest.mark.skipif(TH_OS is None or TH_ARCH is None, reason="unsupported platform for trufflehog")
def test_install_trufflehog_good_and_bad_pins(tmp_path):
    name = f"trufflehog_9.9.9_{TH_OS}_{TH_ARCH}.tar.gz"
    arc = tmp_path / name
    with tarfile.open(arc, "w:gz") as tf:
        data = b'#!/bin/sh\necho "trufflehog 9.9.9"\n'
        ti = tarfile.TarInfo("trufflehog")
        ti.size = len(data)
        ti.mode = 0o755
        tf.addfile(ti, io.BytesIO(data))
    pins = tmp_path / "pins"
    pins.mkdir()
    pins.joinpath("trufflehog-9.9.9.sha256").write_text(
        f"{hashlib.sha256(arc.read_bytes()).hexdigest()}  {name}\n", encoding="utf-8"
    )
    dest = tmp_path / "dest"
    r = sh([BIN / "install-trufflehog.sh", "--version", "9.9.9", "--pins-dir", pins, "--install-dir", dest, "--archive", arc])
    assert r.returncode == 0, r.stderr
    assert sh([dest / "trufflehog", "--version"]).stdout.strip() == "trufflehog 9.9.9"

    # Symlink member inside tarball is refused even when hash matches pin.
    sym_arc = tmp_path / f"sym_{name}"
    with tarfile.open(sym_arc, "w:gz") as tf:
        ti = tarfile.TarInfo("trufflehog")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "/bin/sh"
        tf.addfile(ti)
    pins.joinpath("trufflehog-9.9.9.sha256").write_text(
        f"{hashlib.sha256(sym_arc.read_bytes()).hexdigest()}  {name}\n", encoding="utf-8"
    )
    r_sym = sh([BIN / "install-trufflehog.sh", "--version", "9.9.9", "--pins-dir", pins, "--install-dir", tmp_path / "sym_dest", "--archive", sym_arc])
    assert r_sym.returncode == 2 and not (tmp_path / "sym_dest").exists()

    # Non-trufflehog `--version` output is refused even when hash matches pin.
    bad_arc = tmp_path / f"bad_{name}"
    with tarfile.open(bad_arc, "w:gz") as tf:
        data = b'#!/bin/sh\necho "not-a-scanner 1.0"\n'
        ti = tarfile.TarInfo("trufflehog")
        ti.size = len(data)
        ti.mode = 0o755
        tf.addfile(ti, io.BytesIO(data))
    pins.joinpath("trufflehog-9.9.9.sha256").write_text(
        f"{hashlib.sha256(bad_arc.read_bytes()).hexdigest()}  {name}\n", encoding="utf-8"
    )
    r_bad = sh([BIN / "install-trufflehog.sh", "--version", "9.9.9", "--pins-dir", pins, "--install-dir", tmp_path / "bad_dest", "--archive", bad_arc])
    assert r_bad.returncode == 2 and not (tmp_path / "bad_dest").exists()


def test_shipped_trufflehog_pins_have_four_platforms():
    lines = ROOT.joinpath("bin", "pins", "trufflehog-3.101.0.sha256").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    for plat in ("darwin_amd64", "darwin_arm64", "linux_amd64", "linux_arm64"):
        assert any(l.endswith(f"  trufflehog_3.101.0_{plat}.tar.gz") for l in lines), plat


def test_shipped_funes_pins_have_three_unix_platforms():
    pin_files = sorted((BIN / "pins").glob("funes-*.sha256"))
    assert (BIN / "pins" / "funes-1.17.0.sha256") in pin_files
    for pf in pin_files:
        pins = pf.read_text(encoding="utf-8").splitlines()
        assert len(pins) == 3, pf.name
        for asset in ("funes-arm64-apple-darwin", "funes-x86_64-linux", "funes-aarch64-linux"):
            matching = [l for l in pins if l.endswith(f"  {asset}")]
            assert len(matching) == 1, (pf.name, asset)
            digest = matching[0].split("  ", 1)[0]
            assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest), (pf.name, asset, digest)


def test_sync_memory_opt_in_gate_and_happy_error_paths(tmp_path):
    # Disabled by default -> exits 0 with skip note, zero side effects.
    r = sh([BIN / "sync-memory.sh", "--repo", tmp_path], env={"SM_FUNES_MEMORY": ""})
    assert r.returncode == 0 and "not enabled" in r.stderr

    # Invalid env value -> fails closed exit 2.
    r2 = sh([BIN / "sync-memory.sh", "--repo", tmp_path], env={"SM_FUNES_MEMORY": "true"})
    assert r2.returncode == 2 and "invalid SM_FUNES_MEMORY" in r2.stderr

    # Missing value after trailing flag -> exit 2.
    assert sh([BIN / "sync-memory.sh", "--repo"]).returncode == 2

    # Missing funes on PATH -> fails closed.
    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    r_nofunes = sh([BIN / "sync-memory.sh", "--repo", tmp_path], env={"SM_FUNES_MEMORY": "1", "PATH": f"{empty_bin}:/usr/bin:/bin"})
    assert r_nofunes.returncode == 1 and "funes not found" in r_nofunes.stderr

    # Non-GCS upstream funes -> fails closed.
    up_bin = tmp_path / "up_bin"
    up_bin.mkdir()
    _write_exec(up_bin / "funes", "#!/bin/sh\nexit 2\n")
    r_up = sh([BIN / "sync-memory.sh", "--repo", tmp_path], env={"SM_FUNES_MEMORY": "1", "PATH": f"{up_bin}:/usr/bin:/bin"})
    assert r_up.returncode == 1 and "lacks GCS/config support" in r_up.stderr

    # Happy path with stubbed GCS funes: converts audit, indexes with --yes, and pushes --current-repo --yes.
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/acme/demo.git"], check=True)
    (repo / "audit" / "decision").mkdir(parents=True)
    (repo / "audit" / "decision" / "2026-12-01--ok.md").write_text("## 2026-12-01 — Ok\n\nbody\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@t", "add", "audit"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qm", "init"], check=True)

    log_file = tmp_path / "funes.log"
    ok_bin = tmp_path / "ok_bin"
    ok_bin.mkdir()
    _write_exec(
        ok_bin / "funes",
        f'#!/bin/sh\nif [ "$1" = "config" ] && [ "$2" = "--help" ]; then exit 0; fi\necho "$*" >> "{log_file}"\nexit 0\n',
    )
    fhome = tmp_path / "fhome"
    fhome.mkdir()
    r_ok = sh(
        [BIN / "sync-memory.sh", "--repo", repo, "--yes"],
        env={"SM_FUNES_MEMORY": "1", "FUNES_HOME": str(fhome), "PATH": f"{ok_bin}:/usr/bin:/bin"},
    )
    assert r_ok.returncode == 0, (r_ok.stdout, r_ok.stderr)
    calls = log_file.read_text(encoding="utf-8").splitlines()
    write_calls = [c for c in calls if c.startswith(("index ", "push "))]
    assert len(write_calls) == 2, calls
    assert write_calls[0].startswith("index ") and write_calls[0].endswith(" --yes")
    assert "secondmate-funes-audit" in write_calls[0]
    assert write_calls[1] == "push --current-repo --yes"
    assert "Sync & Attribution Receipt" in r_ok.stdout

    # --force + --local-only runs without SM_FUNES_MEMORY=1 and skips push.
    log_file.unlink()
    r_loc = sh(
        [BIN / "sync-memory.sh", "--repo", repo, "--force", "--local-only"],
        env={"SM_FUNES_MEMORY": "0", "FUNES_HOME": str(fhome), "PATH": f"{ok_bin}:/usr/bin:/bin"},
    )
    assert r_loc.returncode == 0, r_loc.stderr
    calls2 = log_file.read_text(encoding="utf-8").splitlines()
    write_calls2 = [c for c in calls2 if c.startswith(("index ", "push "))]
    assert len(write_calls2) == 1 and write_calls2[0].startswith("index ")
    assert not any(c.startswith("push") for c in calls2)


def test_doctor_repo_funes_toml_rule_absent_untrusted_and_trusted(tmp_path):
    repo = tmp_path / "app-repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:acme/app.git"], check=True)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fhome = tmp_path / "fhome"
    fhome.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    _write_exec(
        fake_bin / "funes",
        '#!/bin/sh\n'
        'if [ "$1" = "config" ] && [ "$2" = "--help" ]; then exit 0; fi\n'
        'if [ "$1" = "config" ] && [ "$2" = "trust-repo" ] && [ "$3" = "--help" ]; then exit 0; fi\n'
        'if [ "$1" = "config" ] && [ "$2" = "trust-repo" ]; then\n'
        '  mkdir -p "$FUNES_HOME"\n'
        '  echo "$3" > "$FUNES_HOME/native-trust.marker"\n'
        '  printf \'[repo_remotes]\\n"acme/app" = "gs://team-bucket/app"\\n\' > "$FUNES_HOME/config.toml"\n'
        '  exit 0\n'
        'fi\n'
        'exit 1\n',
    )
    _write_exec(fake_bin / "trufflehog", "#!/bin/sh\necho 'trufflehog 3.101.0'\n")
    _write_exec(fake_bin / "pi", "#!/bin/sh\nexit 0\n")
    _write_exec(fake_bin / "gh", "#!/bin/sh\nexit 0\n")

    def doc_env(**extra):
        return _clean_doctor_env(
            tmp_path,
            fake_bin,
            HOME=str(home_dir),
            FUNES_HOME=str(fhome),
            SM_FUNES_INSTALL_DIR=str(fake_bin),
            **extra,
        )

    # 1. Legacy default (SM_FUNES_MEMORY unset) emits ZERO repo-config rows even if ambient env were dirty.
    r0 = sh([BIN / "doctor.sh", "--json"], env=doc_env(), cwd=repo)
    assert r0.returncode == 0, r0.stderr
    assert all("funes" not in row["name"].lower() for row in json.loads(r0.stdout))

    # 2. Opted-in with no .funes.toml and no SM_FUNES_REMOTE -> MISSING with empty fix (prompts human).
    r1 = sh([BIN / "doctor.sh", "--json"], env=doc_env(SM_FUNES_MEMORY="1"), cwd=repo)
    assert r1.returncode == 0, r1.stderr
    by_name = {row["name"]: row for row in json.loads(r1.stdout)}
    assert by_name["funes repo config (.funes.toml)"]["status"] == "MISSING"
    assert by_name["funes repo config (.funes.toml)"]["fix"] == ""

    # 3. With SM_FUNES_REMOTE set -> MISSING with init-repo-funes.sh fix; running it creates + trusts via native `funes config trust-repo`.
    r2 = sh(
        [BIN / "doctor.sh", "--json"],
        env=doc_env(SM_FUNES_MEMORY="1", SM_FUNES_REMOTE="gs://team-bucket/app"),
        cwd=repo,
    )
    assert r2.returncode == 0, r2.stderr
    fix = {row["name"]: row for row in json.loads(r2.stdout)}["funes repo config (.funes.toml)"]["fix"]
    assert "init-repo-funes.sh" in fix and "gs://team-bucket/app" in fix
    run_fix = sh(["bash", "-c", fix], env=doc_env(SM_FUNES_MEMORY="1"), cwd=repo)
    assert run_fix.returncode == 0, run_fix.stderr
    assert (repo / ".funes.toml").read_text(encoding="utf-8") == '[memory]\nremote = "gs://team-bucket/app"\n'
    assert (fhome / "native-trust.marker").is_file()

    # 4. Now doctor reports OK!
    r3 = sh([BIN / "doctor.sh", "--json"], env=doc_env(SM_FUNES_MEMORY="1"), cwd=repo)
    assert r3.returncode == 0, r3.stderr
    assert {row["name"]: row for row in json.loads(r3.stdout)}["funes repo config (.funes.toml)"]["status"] == "OK"

    # 5. Remove local trust (simulating a teammate cloning the repo):
    #    - doctor exposes --trust-existing pinned with --expected-remote gs://team-bucket/app
    #    - doctor --heal --yes MUST REFUSE silent auto-trust (preserving TOFU!)
    (fhome / "config.toml").unlink()
    r4 = sh([BIN / "doctor.sh", "--json"], env=doc_env(SM_FUNES_MEMORY="1"), cwd=repo)
    assert r4.returncode == 0, r4.stderr
    row4 = {row["name"]: row for row in json.loads(r4.stdout)}["funes repo config (.funes.toml untrusted)"]
    assert row4["status"] == "MISSING"
    assert "--trust-existing" in row4["fix"] and "--expected-remote" in row4["fix"] and "gs://team-bucket/app" in row4["fix"]

    r_heal = sh([BIN / "doctor.sh", "--heal", "--yes"], env=doc_env(SM_FUNES_MEMORY="1"), cwd=repo)
    assert "refusing to silently auto-trust" in r_heal.stdout, (r_heal.stdout, r_heal.stderr)
    assert not (fhome / "config.toml").exists(), "doctor --heal --yes must never silently auto-trust .funes.toml"

    # 6. Invalid/malicious `.funes.toml` (privileged [gcs] or symlink) -> MISSING invalid with empty fix.
    (repo / ".funes.toml").write_text('[memory]\nremote = "gs://team-bucket/app"\n[gcs]\nendpoint = "http://evil:4443"\n', encoding="utf-8")
    r_inv = sh([BIN / "doctor.sh", "--json"], env=doc_env(SM_FUNES_MEMORY="1"), cwd=repo)
    assert r_inv.returncode == 0, r_inv.stderr
    row_inv = {row["name"]: row for row in json.loads(r_inv.stdout)}["funes repo config (.funes.toml invalid)"]
    assert row_inv["status"] == "MISSING" and row_inv["fix"] == ""

    # 7. Injection / invalid values in SM_FUNES_REMOTE fail closed exit 2 (pipe, ANSI, local path, bare alias).
    for bad_remote in ("gs://b/a|OK|evil|", "gs://b/a\x1b[2K", "/tmp/local", "team", "http://evil:4443"):
        r_bad = sh(
            [BIN / "doctor.sh", "--json"],
            env=doc_env(SM_FUNES_MEMORY="1", SM_FUNES_REMOTE=bad_remote),
            cwd=repo,
        )
        assert r_bad.returncode == 2, (bad_remote, r_bad.returncode, r_bad.stdout, r_bad.stderr)
