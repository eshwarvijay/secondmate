"""Behaviour tests for the CI hardening scripts: pinned installers, run-pr-tests.sh (fake sudo shim), verify-tools-integrity.sh,
the real 'Fetch pinned Secondmate tools' step, and the staged-credential paths of the workflow / run-supervised-review.sh."""
import hashlib, base64, io, os, platform, shutil, socket, stat, subprocess, tarfile, threading
import pytest
import yaml
from conftest import ROOT

BIN = ROOT / "bin"
WF = yaml.safe_load(ROOT.joinpath(".github", "workflows", "reusable-review.yml").read_text())
STEPS = {s["name"]: s for s in WF["jobs"]["review"]["steps"]}
OS = {"Linux": "linux", "Darwin": "darwin"}.get(platform.system(), "unsupported")
ARCH = {"x86_64": "amd64", "AMD64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine(), "unsupported")
needs_platform = pytest.mark.skipif("unsupported" in (OS, ARCH), reason="unsupported platform")


def sh(args, **kw):
    kw.setdefault("env", {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, **kw)


@pytest.mark.parametrize("script", ["install-pig.sh", "install-ponytail.sh", "install-funes.sh", "install-trufflehog.sh", "init-repo-funes.sh", "preserve-worktree-traces.py", "handover.py", "verify-tools-integrity.sh", "run-pr-tests.sh", "repo-signals.py", "lens-curator.py", "rule-table-sync.py", "gate-kernel.py", "worker-loop-guard.py", "loop-controller.py", "eval-bench.py", "route-lenses.py", "repo-map.py", "contract-diff.py", "diff-mutants.py", "live-verify-guard.py", "distill-lessons.py", "os-sandbox.sh"])
def test_selfchecks(script):
    r = sh([BIN / script, "--selfcheck"])
    assert r.returncode == 0 and "OK" in r.stdout + r.stderr or "SKIP" in r.stdout, (r.stdout, r.stderr)


# ---- install-pig.sh -----------------------------------------------------------------------------------

def make_tar(path, members):
    """members: list of (name, kind, data) with kind in file|symlink|hardlink."""
    with tarfile.open(path, "w:gz") as t:
        for name, kind, data in members:
            ti = tarfile.TarInfo(name)
            if kind == "file": ti.size, ti.mode = len(data), 0o755; t.addfile(ti, io.BytesIO(data))
            elif kind == "symlink": ti.type, ti.linkname = tarfile.SYMTYPE, data; t.addfile(ti)
            else: ti.type, ti.linkname = tarfile.LNKTYPE, data; t.addfile(ti)


def pig_case(tmp_path, members=None, pin="auto", pinfile_lines=None, version="9.9.9"):
    name = f"pig-{version}-{OS}-{ARCH}"
    arc = tmp_path / f"{name}.tar.gz"
    make_tar(arc, members if members is not None else [(f"{name}/pig", "file", b"#!/bin/sh\necho fake-pig\n")])
    digest = hashlib.sha256(arc.read_bytes()).hexdigest() if pin == "auto" else pin
    pins = tmp_path / "pins"; pins.mkdir()
    lines = pinfile_lines if pinfile_lines is not None else [f"{digest}  {name}.tar.gz", f"{'1' * 64}  pig-{version}-plan9-amd64.tar.gz"]
    if lines != "none": pins.joinpath(f"pig-{version}.sha256").write_text("\n".join(lines) + "\n")
    dest = tmp_path / "install"
    r = sh([BIN / "install-pig.sh", "--version", version, "--pins-dir", pins, "--install-dir", dest, "--archive", arc])
    return r, dest, name


@needs_platform
def test_pig_good_hash_installs(tmp_path):
    r, dest, _ = pig_case(tmp_path)
    assert r.returncode == 0, r.stderr
    assert sh([dest / "pig"]).stdout.strip() == "fake-pig" and os.access(dest / "pig", os.X_OK)


@needs_platform
@pytest.mark.parametrize("kw", [
    {"pin": "0" * 64},                                   # wrong hash
    {"pinfile_lines": "none"},                           # missing pin file
    {"pinfile_lines": [f"{'a' * 64}  pig-9.9.9-plan9-amd64.tar.gz"]},   # no line for this platform
    {"pinfile_lines": ["not-a-digest  PLAT"]},           # malformed digest (PLAT replaced below)
    {"members": [("pig-9.9.9-PLAT/pig", "symlink", "/bin/sh")]},          # the pig member is a symlink
    {"members": [("pig-9.9.9-PLAT/pig", "file", b"x"), ("pig-9.9.9-PLAT/pig", "hardlink", "pig-9.9.9-PLAT/pig")]},
    {"members": [("../../evil", "file", b"x")]},          # traversal, no pig member
    {"members": []},
])
def test_pig_refuses_and_installs_nothing(tmp_path, kw):
    plat = f"{OS}-{ARCH}"
    kw = {k: ([(n.replace("PLAT", plat), t, d) for n, t, d in v] if k == "members" else
             [l.replace("PLAT", f"pig-9.9.9-{plat}.tar.gz") for l in v] if isinstance(v, list) else v) for k, v in kw.items()}
    r, dest, _ = pig_case(tmp_path, **kw)
    assert r.returncode == 2, (r.returncode, r.stderr)
    assert not dest.exists() and not (tmp_path.parent / "evil").exists()


@needs_platform
def test_pig_verifies_hash_before_extracting(tmp_path):
    # an archive that would extract fine but whose hash is wrong must never even be listed/extracted: corrupt gz + good pin of the wrong bytes
    name = f"pig-9.9.9-{OS}-{ARCH}"
    arc = tmp_path / f"{name}.tar.gz"; arc.write_bytes(b"not a tarball at all")
    pins = tmp_path / "pins"; pins.mkdir(); pins.joinpath("pig-9.9.9.sha256").write_text(f"{'b' * 64}  {name}.tar.gz\n")
    r = sh([BIN / "install-pig.sh", "--version", "9.9.9", "--pins-dir", pins, "--install-dir", tmp_path / "i", "--archive", arc])
    assert r.returncode == 2 and "sha256 mismatch" in r.stderr


def test_pig_rejects_bad_version_and_args(tmp_path):
    for args in (["--version", "1.0/../x", "--pins-dir", tmp_path, "--install-dir", tmp_path / "d"], ["--bogus"], []):
        assert sh([BIN / "install-pig.sh", *args]).returncode == 2


def test_shipped_pig_pins_are_exactly_the_four_lines():
    lines = ROOT.joinpath("bin", "pins", "pig-0.7.0.sha256").read_text().splitlines()
    assert lines == [
        "6c744b3b1368fb8272dfa64033f06c0207822dede05f1ac0df838e960d7e3ac1  pig-0.7.0-darwin-amd64.tar.gz",
        "d87c65e03acec77c8fa3ced323c27f27386b69bdeca80fde56008c85d47ad1a4  pig-0.7.0-darwin-arm64.tar.gz",
        "0b5ab7cb5f680e7d3353bdaa3a1018863c3c3552f88bec730370668e5819995a  pig-0.7.0-linux-amd64.tar.gz",
        "88d2dcb4a4852a980dc1ca9202eed9455ff8fb011553c8db62c1b85c676a366b  pig-0.7.0-linux-arm64.tar.gz"]


# ---- install-ponytail.sh --------------------------------------------------------------------------------

def sri(path): return "sha512-" + base64.b64encode(hashlib.sha512(pathlib_read(path)).digest()).decode()
def pathlib_read(p): return open(p, "rb").read()


def pony_case(tmp_path, members=None, pin="auto", pin_file=True, version="9.9.9"):
    tgz = tmp_path / "p.tgz"
    make_tar(tgz, members if members is not None else [("package/package.json", "file", b"{}"), ("package/skills/ponytail/SKILL.md", "file", b"skill")])
    pins = tmp_path / "pins"; pins.mkdir()
    if pin_file: pins.joinpath(f"ponytail-{version}.integrity").write_text((sri(tgz) if pin == "auto" else pin) + "\n")
    dest = tmp_path / "dest"
    return sh([BIN / "install-ponytail.sh", "--version", version, "--pins-dir", pins, "--dest", dest, "--tarball", tgz]), dest


def test_ponytail_good_integrity_installs_where_the_workflow_expects(tmp_path):
    r, dest = pony_case(tmp_path)
    assert r.returncode == 0, r.stderr
    assert dest.joinpath("node_modules", "opencode-ponytail", "skills", "ponytail", "SKILL.md").read_text() == "skill"


@pytest.mark.parametrize("kw", [
    {"pin": "sha512-AAAA"},
    {"pin_file": False},
    {"members": [("package/skills/ponytail/SKILL.md", "symlink", "/etc/passwd")]},
    {"members": [("package/skills/ponytail/SKILL.md", "file", b"x"), ("package/l", "symlink", "../..")]},
    {"members": [("package/skills/ponytail/SKILL.md", "file", b"x"), ("package/h", "hardlink", "package/skills/ponytail/SKILL.md")]},
    {"members": [("package/skills/ponytail/SKILL.md", "file", b"x"), ("package/../../evil", "file", b"x")]},
    {"members": [("../evil", "file", b"x"), ("package/skills/ponytail/SKILL.md", "file", b"x")]},
    {"members": [("package/package.json", "file", b"{}")]},        # no SKILL.md
])
def test_ponytail_refuses_and_installs_nothing(tmp_path, kw):
    r, dest = pony_case(tmp_path, **kw)
    assert r.returncode == 2, (r.returncode, r.stderr)
    assert not dest.exists() and not (tmp_path.parent / "evil").exists() and not (tmp_path / "evil").exists()


def test_shipped_ponytail_pin_matches_registry_value():
    assert ROOT.joinpath("bin", "pins", "ponytail-4.7.3.integrity").read_text().strip() == \
        "sha512-MioIh90zpRq09nYtHaGYvScUyFdsXtyf+1NrCPxPP4ndhARvCM7DXgv3DafRd6AyRXhl2zR0lhkRgmnRtjl03A=="


# ---- run-pr-tests.sh (fake sudo shim: same user, so only argv/env/flow are asserted; isolation itself: tests/test_pr_test_isolation_docker.py) ----

SHIM = """#!/usr/bin/env bash
echo "$*" | tr '\\n' ' ' >> "$FAKE_SUDO_LOG"; echo >> "$FAKE_SUDO_LOG"
[ -z "${FAKE_SUDO_FAIL:-}" ] || exit 1
[ "$1" = -n ] && [ "$2" = -u ] || exit 1
shift 3; [ "${1:-}" != -H ] || shift
case "$1" in pkill) exit 0 ;; pgrep) exit 1 ;; esac
exec "$@"
"""


def other_user():
    import pwd
    me = os.getuid()
    for n in ("nobody", "daemon", "_nobody"):
        try:
            if pwd.getpwnam(n).pw_uid not in (0, me): return n
        except KeyError: pass
    pytest.skip("no unprivileged user name available")


class Rig:
    def __init__(self, tmp_path):
        self.t = tmp_path.resolve(); self.user = other_user()
        for d in ("bin", "ws", "tools", "rt"): (self.t / d).mkdir()
        (self.t / "home" / self.user).mkdir(parents=True)
        (self.t / "bin" / "sudo").write_text(SHIM); (self.t / "bin" / "sudo").chmod(0o755)
        (self.t / "ws" / "a.txt").write_text("hello\n"); (self.t / "ws" / "link").symlink_to(self.t / "outside-secret")
        (self.t / "outside-secret").write_text("S3CRET")
        self.sudo_log = self.t / "sudo.log"; self.sudo_log.write_text("")

    def run(self, cmd, extra_env=None, user=None, path=None, lock=True):
        if lock:   # a real sudo would run as another user that cannot write these: emulate with read-only modes
            for d in ("ws", "tools", "rt"): os.chmod(self.t / d, 0o555)
        env = {"PATH": path or f"{self.t / 'bin'}:{os.environ['PATH']}", "HOME": str(self.t), "FAKE_SUDO_LOG": str(self.sudo_log),
               "SM_TOOLS_DIR": str(self.t / "tools"), "RUNNER_TEMP": str(self.t / "rt"), "SM_PR_TEST_HOME_BASE": str(self.t / "home"),
               "SM_PR_TEST_PROBE": "127.0.0.1:1", "GITHUB_TOKEN": "leak-me", "GITHUB_ENV": "/leak", "AWS_SECRET_ACCESS_KEY": "leak-me", **(extra_env or {})}
        return sh([BIN / "run-pr-tests.sh", "--user", user or self.user, "--workspace", self.t / "ws", "--log", self.t / "tests.log", "--", cmd], env=env)

    def work(self): return self.t / "home" / self.user / "work"

    def close(self):
        subprocess.run(["chmod", "-R", "u+rwX", str(self.t)])


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path); yield r; r.close()


def test_pr_tests_exit_status_passthrough_log_copy_and_scrubbed_env(rig):
    r = rig.run("cat a.txt; readlink link; env | sort; pwd; exit 7")
    assert r.returncode == 7, (r.stdout, r.stderr)
    log = rig.t.joinpath("tests.log").read_text()
    assert log == r.stdout                                              # stdout+stderr teed to --log
    assert "hello" in log and f"{rig.t}/outside-secret" in log          # the symlink was archived as a link, content not copied
    assert "S3CRET" not in log and "leak-me" not in log and "GITHUB_ENV" not in log and "/leak" not in log
    assert f"HOME={rig.t}/home/{rig.user}" in log and "CI=true" in log and "TERM=dumb" in log and "LANG=C.UTF-8" in log
    assert "PATH=/usr/local/bin:/usr/bin:/bin" in log and log.rstrip().splitlines()[-1] == str(rig.work())
    assert not rig.work().exists()                                      # work dir removed afterwards
    assert rig.run("true").returncode == 0 and rig.run("false").returncode == 1


def test_pr_tests_sudo_argv_and_process_kill(rig):
    rig.run("echo hi; exit 3")
    lines = rig.sudo_log.read_text().splitlines()
    run = [l for l in lines if " -H env -i HOME=" in l]
    assert len(run) == 1 and run[0].startswith(f"-n -u {rig.user} -H env -i HOME={rig.t}/home/{rig.user} PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 CI=true TERM=dumb bash -o pipefail -c cd {rig.work()} && echo hi; exit 3")
    assert all(l.startswith(f"-n -u {rig.user} ") for l in lines)
    assert any(f"pkill -KILL -u {rig.user}" in l for l in lines) and any(f"pgrep -u {rig.user}" in l for l in lines)
    assert any(" tar -xf - -C " + str(rig.work()) in l for l in lines)   # copy extracted by the unprivileged user
    assert lines.index(run[0]) > max(i for i, l in enumerate(lines) if "test -w" in l)   # self-test strictly before the tests


def test_pr_tests_command_is_not_interpreted_by_the_trusted_side(rig):
    marker = rig.t / "pwned"
    r = rig.run(f"echo '$(touch {marker})' ; echo $HOME")
    assert r.returncode == 0 and not marker.exists() and f"$(touch {marker})" in r.stdout


def test_pr_tests_cleans_up_even_when_the_command_fails_and_leaves_no_files(rig):
    r = rig.run("mkdir -p d/e; chmod 000 d/e; echo x > f; exit 9")
    assert r.returncode == 9 and not rig.work().exists()


def test_pr_tests_fails_closed_when_isolation_selftest_fails(rig):
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen()
    try:
        r = rig.run("echo RAN > ran-marker; echo RAN", {"SM_PR_TEST_PROBE": f"127.0.0.1:{srv.getsockname()[1]}"})
    finally: srv.close()
    assert r.returncode == 2 and "isolation self-test failed" in r.stderr and "RAN" not in r.stdout
    assert not rig.work().exists() and not any("-H env -i HOME=" in l for l in rig.sudo_log.read_text().splitlines())


@pytest.mark.parametrize("which", ["ws", "tools", "rt"])
def test_pr_tests_fails_closed_when_a_protected_path_is_writable(rig, which):
    for d in ("ws", "tools", "rt"): os.chmod(rig.t / d, 0o555)
    os.chmod(rig.t / which, 0o755)
    r = rig.run("echo RAN", lock=False)
    assert r.returncode == 2 and "can write" in r.stderr and "RAN" not in r.stdout and not rig.work().exists()


def test_pr_tests_fails_closed_without_usable_sudo(rig):
    r = rig.run("echo RAN", {"FAKE_SUDO_FAIL": "1"})
    assert r.returncode == 2 and "sudo -n -u" in r.stderr and "RAN" not in r.stdout
    bindir = rig.t / "nosudo"; bindir.mkdir()
    for tool in ("bash", "env", "tar", "tee", "id", "grep", "cat", "sleep", "seq", "touch", "mkdir", "rm", "chmod", "awk", "dirname", "tr", "cut", "head", "sort"):
        if shutil.which(tool): (bindir / tool).symlink_to(shutil.which(tool))
    r = rig.run("echo RAN", path=str(bindir))
    assert r.returncode == 2 and "sudo not found" in r.stderr


def test_pr_tests_rejects_bad_users_and_missing_env(rig):
    for user in ("root", os.environ.get("USER") or __import__("getpass").getuser(), "no-such-user-xyz", "Bad User", "a;b"):
        r = rig.run("echo RAN", user=user)
        assert r.returncode == 2 and "RAN" not in r.stdout, user
    r = rig.run("echo RAN", {"SM_TOOLS_DIR": ""})
    assert r.returncode == 2


# ---- verify-tools-integrity.sh ------------------------------------------------------------------------

def git(d, *a): return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()


def tools_repo(tmp_path):
    d = tmp_path / "tools"; d.mkdir(); git(d, "init", "-q", "-b", "main")
    (d / "bin").mkdir(); (d / "bin" / "x.sh").write_text("echo ok\n"); git(d, "add", "bin/x.sh"); git(d, "commit", "-qm", "c")
    return d, git(d, "rev-parse", "HEAD")


def verify(d, sha, **env): return sh([BIN / "verify-tools-integrity.sh"], env={**os.environ, "SM_TOOLS_DIR": str(d), "SM_TOOLS_SHA": sha, **env})


def test_verify_tools_integrity_detects_every_tamper_kind(tmp_path):
    d, sha = tools_repo(tmp_path)
    assert verify(d, sha).returncode == 0
    (d / "bin" / "x.sh").write_text("echo pwned\n"); assert verify(d, sha).returncode == 1
    git(d, "checkout", "-q", "bin/x.sh"); assert verify(d, sha).returncode == 0
    (d / "bin" / "json.py").write_text("# shadow\n"); assert verify(d, sha).returncode == 1            # planted shadow module
    (d / "bin" / "json.py").unlink()
    (d / "bin" / "__pycache__").mkdir(); (d / "bin" / "__pycache__" / "a.pyc").write_text("x")
    assert verify(d, sha).returncode == 1; shutil.rmtree(d / "bin" / "__pycache__")                  # stray bytecode
    git(d, "commit", "-q", "--allow-empty", "-m", "moved"); assert verify(d, sha).returncode == 1    # HEAD moved off the pinned sha
    assert verify(d, "f" * 40).returncode == 1 and verify(d, "short").returncode == 1


def test_verify_tools_integrity_refuses_symlinked_or_missing_dir(tmp_path):
    d, sha = tools_repo(tmp_path)
    (tmp_path / "ln").symlink_to(d)
    assert verify(tmp_path / "ln", sha).returncode == 1 and verify(tmp_path / "nope", sha).returncode == 1
    assert sh([BIN / "verify-tools-integrity.sh"], env={k: v for k, v in os.environ.items() if not k.startswith("SM_TOOLS")}).returncode != 0


def test_verify_ignores_a_booby_trapped_git_config(tmp_path):
    d, sha = tools_repo(tmp_path); marker = tmp_path / "ran"
    with open(d / ".git" / "config", "a") as f: f.write(f"[core]\n\tfsmonitor = touch {marker}\n")
    verify(d, sha)
    assert not marker.exists()


# ---- the real 'Fetch pinned Secondmate tools' step against a local remote ----------------------------------------

def run_fetch(tmp_path, ref, repo="o/r", remote=None, allow=False):
    rt = tmp_path / "rt"; rt.mkdir(exist_ok=True); genv = tmp_path / "ghenv"; genv.write_text("")
    env = {**os.environ, "RUNNER_TEMP": str(rt), "GITHUB_ENV": str(genv), "TOOLS_REPO": repo, "TOOLS_REF": ref, "ALLOW_UNPINNED": "true" if allow else "false",
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.file://{remote}/.insteadOf", "GIT_CONFIG_VALUE_0": "https://github.com/"}
    r = sh(["bash", "-c", STEPS["Fetch pinned Secondmate tools"]["run"]], env=env, cwd=tmp_path)
    return r, rt, dict(l.split("=", 1) for l in genv.read_text().splitlines())


@pytest.fixture
def remote(tmp_path):
    base = tmp_path / "remote"; (base / "o").mkdir(parents=True); d = base / "o" / "r"; d.mkdir(); git(d, "init", "-q", "-b", "main")
    (d / "bin").mkdir(); shutil.copy(BIN / "verify-tools-integrity.sh", d / "bin"); git(d, "add", "bin"); git(d, "commit", "-qm", "c")
    return base, d, git(d, "rev-parse", "HEAD")


def test_fetch_step_creates_pinned_readonly_tools_dir_outside_workspace(tmp_path, remote):
    base, d, sha = remote
    for ref in (sha,):
        r, rt, env = run_fetch(tmp_path, ref, remote=base)
        assert r.returncode == 0, r.stderr
        assert "::warning::" not in r.stdout                               # a pinned SHA is silent
        tools = pathlib_resolve(env["SM_TOOLS_DIR"])
        assert tools.parent == rt.resolve() and tools.name.startswith("secondmate-tools-") and env["SM_TOOLS_SHA"] == sha and env["PYTHONDONTWRITEBYTECODE"] == "1"
        assert git(tools, "rev-parse", "HEAD") == sha and git(tools, "status", "--porcelain", "--ignored") == ""
        assert not any(p.stat().st_mode & 0o022 for p in [tools, *tools.rglob("*")] if not p.is_symlink())
        assert verify(tools, sha).returncode == 0
        (tools / "bin" / "json.py").write_text("x")                     # a later plant (owner can still write) is caught
        assert verify(tools, sha).returncode == 1


def pathlib_resolve(p):
    import pathlib
    return pathlib.Path(p).resolve()


@pytest.mark.parametrize("ref", ["main", "", "v1", "refs/heads/main", "HEAD", "abc1234", "SHA"])
def test_fetch_step_refuses_a_mutable_or_short_ref_by_default(tmp_path, remote, ref):
    base, d, sha = remote
    ref = sha[:7] if ref == "abc1234" else sha[:39] if ref == "SHA" else ref
    r, rt, env = run_fetch(tmp_path, ref, remote=base)
    assert r.returncode == 2 and "full 40-hex" in r.stderr and "allow-unpinned-tools-ref" in r.stderr
    assert "SM_TOOLS_DIR" not in env and not list(rt.glob("secondmate-tools-*"))      # nothing was fetched at all


def test_fetch_step_optout_allows_a_branch_with_a_loud_warning(tmp_path, remote):
    base, d, sha = remote
    r, rt, env = run_fetch(tmp_path, "main", remote=base, allow=True)
    assert r.returncode == 0, r.stderr
    assert "::warning::allow-unpinned-tools-ref is true" in r.stdout and "mutable" in r.stdout and "self-consistent" in r.stdout
    assert env["SM_TOOLS_SHA"] == sha
    for bad in ("", "--upload-pack=x", "bad ref"):      # the opt-out is not a bypass of the character check
        r, rt, env = run_fetch(tmp_path, bad, remote=base, allow=True)
        assert r.returncode == 2, bad


def test_fetch_step_rejects_unsafe_inputs_and_wrong_sha(tmp_path, remote):
    base, d, sha = remote
    for repo, ref in (("o/r", "--upload-pack=touch /tmp/x"), ("o/r", "-x"), ("../etc/r", sha), ("o r/x", sha), ("o/r", "bad ref"), ("o/r", "0" * 40)):
        r, rt, env = run_fetch(tmp_path, ref, repo=repo, remote=base)
        assert r.returncode != 0 and "SM_TOOLS_DIR" not in env, (repo, ref)


# ---- staged credentials: the real context step and run-supervised-review.sh --------------------------------

def curl_shim(tmp_path):
    b = tmp_path / "shim"; b.mkdir(exist_ok=True)
    (b / "curl").write_text('#!/usr/bin/env bash\necho "$*" >> "$CURL_LOG"\nout=""\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done\n'
                            'body=\'{"fields":{"summary":"S","description":"D"},"comments":[],"total":0}\'\n[ -n "$out" ] && echo "$body" > "$out" || echo "$body"\n')
    (b / "curl").chmod(0o755)
    return b


def run_context(tmp_path, staged=None, **env):
    rt = tmp_path / "rt"; rt.mkdir(exist_ok=True); out = tmp_path / "out"; out.write_text("")
    tools = tmp_path / "faketools" / "bin"; tools.mkdir(parents=True, exist_ok=True)
    (tools / "sm-gcloud").write_text(f"#!/usr/bin/env bash\ntouch {tmp_path}/gcloud-called\necho gcloud-secret\n"); (tools / "sm-gcloud").chmod(0o755)
    e = {**os.environ, "PATH": f"{curl_shim(tmp_path)}:{os.environ['PATH']}", "CURL_LOG": str(tmp_path / "curl.log"), "RUNNER_TEMP": str(rt), "GITHUB_OUTPUT": str(out),
         "SM_TOOLS_DIR": str(tmp_path / "faketools"), "JIRA_BASE_URL_INPUT": "https://jira.example", "PR_TITLE": "PROJ-1 t", "PR_BRANCH": "b",
         "BASE_SHA": "a" * 40, "HEAD_SHA": "b" * 40, "STAGED_CREDENTIALS_DIR": str(staged) if staged else "", "JIRA_AC_FIELD": "", **env}
    return sh(["bash", "-c", STEPS["Read PR identity and Jira requirements"]["run"]], env=e, cwd=tmp_path)


def staged_dir(tmp_path, **files):
    d = tmp_path / "staged"; d.mkdir(exist_ok=True)
    for k, v in files.items(): (d / k.replace("_", "-")).write_text(v)
    return d


def test_context_step_reads_jira_credentials_from_staged_files_without_gcloud(tmp_path):
    d = staged_dir(tmp_path, jira_email="svc@example.com\n", jira_api_token="tok-123\n")
    r = run_context(tmp_path, d)
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "gcloud-called").exists()
    assert "-u svc@example.com:tok-123 " in (tmp_path / "curl.log").read_text() and "::add-mask::tok-123" in r.stdout


@pytest.mark.parametrize("break_it", ["missing-token", "empty-email", "symlink-email", "dir-email"])
def test_context_step_fails_closed_on_bad_staged_files(tmp_path, break_it):
    d = staged_dir(tmp_path, jira_email="svc@example.com\n", jira_api_token="tok-123\n")
    if break_it == "missing-token": (d / "jira-api-token").unlink()
    elif break_it == "empty-email": (d / "jira-email").write_text("")
    elif break_it == "symlink-email": (d / "jira-email").unlink(); (d / "jira-email").symlink_to(tmp_path / "real")  ; (tmp_path / "real").write_text("a@b")
    else: (d / "jira-email").unlink(); (d / "jira-email").mkdir()
    r = run_context(tmp_path, d)
    assert r.returncode != 0 and not (tmp_path / "curl.log").exists() and not (tmp_path / "gcloud-called").exists(), r.stderr


def test_context_step_legacy_gcloud_flow_untouched_when_dir_unset(tmp_path):
    r = run_context(tmp_path, None, JIRA_GCP_PROJECT="p", JIRA_EMAIL_SECRET="e", JIRA_API_TOKEN_SECRET="t")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "gcloud-called").exists() and "-u gcloud-secret:gcloud-secret " in (tmp_path / "curl.log").read_text()


def review_rig(tmp_path, staged=None):
    """Copy run-supervised-review.sh into a fake tools dir with stub helpers; a fake `pig` records the credentials file it is handed."""
    tools = tmp_path / "tools"; (tools / "bin").mkdir(parents=True)
    shutil.copy(BIN / "run-supervised-review.sh", tools / "bin")
    for n in ("pr-review-state.py", "build-supervisor-context.py"): (tools / "bin" / n).write_text("import sys\n")
    (tools / "bin" / "supervisor-prompt.md").write_text("p")
    (tools / "bin" / "sm-gcloud").write_text(f"#!/usr/bin/env bash\ntouch {tmp_path}/gcloud-called\nprintf legacy-creds\n"); (tools / "bin" / "sm-gcloud").chmod(0o755)
    shim = tmp_path / "shim"; shim.mkdir()
    (shim / "pig").write_text(f'#!/usr/bin/env bash\ncat "$AWS_SHARED_CREDENTIALS_FILE" > {tmp_path}/seen-creds\nexit 1\n'); (shim / "pig").chmod(0o755)
    ws = tmp_path / "ws"; ws.mkdir(); git(ws, "init", "-q", "-b", "main"); (ws / "f").write_text("1"); git(ws, "add", "f"); git(ws, "commit", "-qm", "1")
    base = git(ws, "rev-parse", "HEAD"); (ws / "auth").mkdir(); (ws / "auth" / "a.py").write_text("x"); git(ws, "add", "auth"); git(ws, "commit", "-qm", "2")   # non-empty `mandatory` (bash 3.2 + set -u)
    rt = tmp_path / "rt"; rt.mkdir(); (rt / "prior.json").write_text("{}"); (rt / "waivers.json").write_text("[]")   # non-empty: bash 3.2 + set -u
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}", "RUNNER_TEMP": str(rt), "GITHUB_WORKSPACE": str(ws), "JIRA_KEY": "P-1", "SM_CHECKER_MODEL": "m",
           "SUPERVISOR_MODEL": "m", "AWS_REGION": "r", "CLOUDSDK_CONFIG": str(tmp_path), "AWS_PROFILE_NAME": "default", "SM_TOOLS_DIR": str(tools),
           "PONYTAIL_SKILL": "x", "REVIEW_LENSES": "qa/coverage", "TEST_STATUS": "pass", "REVIEW_MODE": "full-ci-review", "REVIEW_BASE_SHA": base,
           "ATTESTED_SHA": "", "BEDROCK_GCP_PROJECT": "p", "BEDROCK_CREDENTIALS_SECRET": "s", "STAGED_CREDENTIALS_DIR": str(staged) if staged else ""}
    return tools, env, rt


def test_review_script_copies_staged_bedrock_credentials_and_never_calls_gcloud(tmp_path):
    d = tmp_path / "staged"; d.mkdir(); (d / "bedrock-credentials").write_text("[default]\naws_access_key_id=FAKE\n")
    tools, env, rt = review_rig(tmp_path, d)
    r = sh([tools / "bin" / "run-supervised-review.sh"], env=env)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "seen-creds").read_text() == "[default]\naws_access_key_id=FAKE\n"        # pig got the staged content...
    assert not (tmp_path / "gcloud-called").exists() and not (rt / "secondmate-bedrock-credentials").exists()   # ...no gcloud, copy removed after


@pytest.mark.parametrize("break_it", ["missing", "empty", "symlink"])
def test_review_script_fails_closed_on_bad_staged_bedrock_file(tmp_path, break_it):
    d = tmp_path / "staged"; d.mkdir(); f = d / "bedrock-credentials"
    if break_it == "empty": f.write_text("")
    elif break_it == "symlink": (tmp_path / "real").write_text("x"); f.symlink_to(tmp_path / "real")
    tools, env, rt = review_rig(tmp_path, d)
    r = sh([tools / "bin" / "run-supervised-review.sh"], env=env)
    assert r.returncode == 1 and not (tmp_path / "seen-creds").exists() and not (tmp_path / "gcloud-called").exists()


def test_review_script_legacy_sm_gcloud_flow_when_dir_unset(tmp_path):
    tools, env, rt = review_rig(tmp_path, None)
    r = sh([tools / "bin" / "run-supervised-review.sh"], env=env)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "gcloud-called").exists() and (tmp_path / "seen-creds").read_text() == "legacy-creds"
