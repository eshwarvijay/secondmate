"""Strict `claim-ledger.py status --json` + invalid-mode behaviour. Hermetic temp ledgers only."""
import json, os, pathlib, subprocess, sys
import pytest

CLI = pathlib.Path(__file__).resolve().parent.parent / "bin" / "claim-ledger.py"


def run(*a, ledger, mode=None, cwd=None):
    env = dict(os.environ, SM_CLAIM_LEDGER=str(ledger))
    env.pop("SM_TEAM_MODE", None)
    if mode is not None:
        env["SM_TEAM_MODE"] = mode
    return subprocess.run([sys.executable, str(CLI), *a], env=env, cwd=cwd, capture_output=True, text=True)


def test_status_json_fields_no_token(tmp_path):
    led = tmp_path / "c.jsonl"
    out = run("claim", "--task-id", "a", "--owner", "full owner x=y", "--scope", "symbol:S=replace", ledger=led)
    tok = out.stdout.split("token=")[1].strip()
    p = run("status", "--json", ledger=led)
    assert p.returncode == 0 and tok not in p.stdout
    c = json.loads(p.stdout)["claims"]
    assert len(c) == 1 and c[0]["owner"] == "full owner x=y" and c[0]["task_id"] == "a"
    assert c[0]["scope"] == "symbol:S" and c[0]["operation"] == "replace" and "token" not in c[0]


def test_status_json_empty_and_missing(tmp_path):
    p = run("status", "--json", ledger=tmp_path / "none.jsonl")
    assert p.returncode == 0 and json.loads(p.stdout) == {"claims": []}


def _claim(task="a", owner="o", tok="a" * 32):
    return json.dumps({"ev": "claimed", "task_id": task, "owner": owner, "token": tok, "ts": "1"})


@pytest.mark.parametrize("lines", [
    ["{bad"],
    [_claim(), _claim(owner="o2")],
    [_claim(), json.dumps({"ev": "released", "task_id": "a", "owner": "zz"})],
    [json.dumps({"ev": "released", "task_id": "a", "owner": "o"})],
    [_claim(tok="short")],
    [_claim(task="../x")],
    [json.dumps({"ev": "stolen", "task_id": "a", "owner": "o", "token": "b" * 32, "reason": " "})],
])
@pytest.mark.parametrize("mode", [None, "1"])
def test_status_json_strict_even_without_team_mode(tmp_path, lines, mode):
    led = tmp_path / "c.jsonl"
    led.write_text("\n".join(lines) + "\n")
    p = run("status", "--json", ledger=led, mode=mode)
    assert p.returncode == 3 and "UNKNOWN" in p.stderr and p.stdout == ""


def test_status_json_broken_symlink_and_enotdir_and_dir(tmp_path):
    (tmp_path / "ln").symlink_to(tmp_path / "gone")
    (tmp_path / "f").write_text("x")
    (tmp_path / "d").mkdir()
    for led in (tmp_path / "ln", tmp_path / "f" / "c.jsonl", tmp_path / "d"):
        p = run("status", "--json", ledger=led)
        assert p.returncode == 3 and p.stdout == "", (led, p.stderr)


def test_invalid_mode_rejected_before_mutation(tmp_path):
    led = tmp_path / "c.jsonl"
    p = run("claim", "--task-id", "a", "--owner", "o", ledger=led, mode="typo")
    assert p.returncode == 2 and not led.exists()
    p = run("status", "--json", ledger=led, mode="typo")
    assert p.returncode == 2


def test_default_path_uses_cwd_repo_absolute(tmp_path):
    repo = tmp_path / "r"; repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env = dict(os.environ); env.pop("SM_CLAIM_LEDGER", None); env.pop("SM_LOOP_STATE", None)
    sub = repo / "sub"; sub.mkdir()
    subprocess.run([sys.executable, str(CLI), "claim", "--task-id", "a", "--owner", "o"], cwd=sub, env=env, check=True, capture_output=True)
    assert (repo / ".secondmate" / "claims.jsonl").exists()
    p = subprocess.run([sys.executable, str(CLI), "status", "--json"], cwd=repo, env=env, capture_output=True, text=True)
    assert json.loads(p.stdout)["claims"][0]["task_id"] == "a"


def test_json_outside_git_without_ledger_is_unknown(tmp_path):
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(tmp_path)); env.pop("SM_CLAIM_LEDGER", None); env.pop("SM_LOOP_STATE", None)
    env.pop("SM_TEAM_MODE", None)
    p = subprocess.run([sys.executable, str(CLI), "status", "--json"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert p.returncode == 3 and p.stdout == ""


# ---- review follow-ups ------------------------------------------------------------------------

def _tok():
    return "c" * 32


@pytest.mark.parametrize("owner", ["", "   ", "\t", " \n "])
@pytest.mark.parametrize("cmd", ["claim", "steal", "release"])
@pytest.mark.parametrize("mode", [None, "1"])
def test_blank_owner_rejected_before_any_lock_or_write(tmp_path, owner, cmd, mode):
    # ledger dir does not exist: a blank owner must not even create it (no mkdir, no lock file, no record)
    led = tmp_path / "newdir" / "c.jsonl"
    args = {"claim": ["claim", "--task-id", "a", "--owner", owner],
            "steal": ["steal", "--task-id", "a", "--owner", owner, "--reason", "why"],
            "release": ["release", "--task-id", "a", "--owner", owner, "--token", _tok()]}[cmd]
    p = run(*args, ledger=led, mode=mode)
    assert p.returncode != 0 and "owner" in p.stderr
    assert not (tmp_path / "newdir").exists()


@pytest.mark.parametrize("cmd", ["claim", "steal"])
def test_blank_owner_leaves_existing_ledger_and_lock_untouched(tmp_path, cmd):
    led = tmp_path / "c.jsonl"
    assert run("claim", "--task-id", "a", "--owner", "o", ledger=led).returncode == 0
    before = led.read_bytes()
    before_dir = sorted(x.name for x in tmp_path.iterdir())
    extra = ["--reason", "r"] if cmd == "steal" else []
    p = run(cmd, "--task-id", "b", "--owner", "   ", *extra, ledger=led)
    assert p.returncode != 0
    assert led.read_bytes() == before and sorted(x.name for x in tmp_path.iterdir()) == before_dir
    # history stays readable
    assert run("status", "--json", ledger=led).returncode == 0


def test_valid_owner_preserved_exactly_no_normalization(tmp_path):
    led = tmp_path / "c.jsonl"
    owner = "  padded  owner\t"
    assert run("claim", "--task-id", "a", "--owner", owner, ledger=led).returncode == 0
    assert json.loads(run("status", "--json", ledger=led).stdout)["claims"][0]["owner"] == owner
    assert json.loads(led.read_text())["owner"] == owner


def test_whitespace_owner_in_history_is_unknown(tmp_path):
    led = tmp_path / "c.jsonl"
    led.write_text(_claim(owner="   ") + "\n")
    p = run("status", "--json", ledger=led)
    assert p.returncode == 3 and p.stdout == ""


def _stolen(owner="n", prev="UNSET", task="a", tok="b" * 32):
    r = {"ev": "stolen", "task_id": task, "owner": owner, "token": tok, "ts": "2", "reason": "because"}
    if prev != "UNSET":
        r["previous_owner"] = prev
    return json.dumps(r)


@pytest.mark.parametrize("lines", [
    [_claim(owner="o"), _stolen(prev="WRONG")],            # wrong predecessor
    [_claim(owner="o"), _stolen()],                         # missing predecessor for an existing claim
    [_claim(owner="o"), _stolen(prev=None)],                # null is not the actual owner
    [_claim(owner="o"), _stolen(prev="o ")],                # no normalization of predecessor
    [_stolen(prev="ghost")],                                # predecessor named but no claim open
    [_stolen(prev=None)],                                   # present-but-null with no claim: must be absent
    [_claim(owner="o"), _stolen(owner="n", prev="o"), _stolen(owner="m", prev="o", tok="d" * 32)],  # stale chain
    [_claim(owner="o"), json.dumps({"ev": "released", "task_id": "a", "owner": "o"}), _stolen(prev="o")],
])
@pytest.mark.parametrize("mode", [None, "1"])
def test_stolen_previous_owner_contradiction_is_unknown(tmp_path, lines, mode):
    led = tmp_path / "c.jsonl"
    led.write_text("\n".join(lines) + "\n")
    p = run("status", "--json", ledger=led, mode=mode)
    assert p.returncode == 3 and "UNKNOWN" in p.stderr and p.stdout == ""


def test_stolen_valid_provenance_and_real_writer_roundtrip(tmp_path):
    led = tmp_path / "c.jsonl"
    led.write_text("\n".join([_claim(owner="o"), _stolen(owner="n", prev="o"),
                              _stolen(owner="m", prev="n", tok="d" * 32)]) + "\n")
    p = run("status", "--json", ledger=led)
    assert p.returncode == 0 and json.loads(p.stdout)["claims"][0]["owner"] == "m"
    # real writer: steal with and without an open claim yields strict-valid history
    led2 = tmp_path / "d.jsonl"
    assert run("steal", "--task-id", "a", "--owner", "x", "--reason", "r", ledger=led2).returncode == 0
    assert run("steal", "--task-id", "a", "--owner", " y ", "--reason", "r", ledger=led2).returncode == 0
    p = run("status", "--json", ledger=led2)
    assert p.returncode == 0 and json.loads(p.stdout)["claims"][0]["owner"] == " y "
    recs = [json.loads(l) for l in led2.read_text().splitlines()]
    assert "previous_owner" not in recs[0] and recs[1]["previous_owner"] == "x"


def test_broken_ancestor_symlink_hides_history_unknown(tmp_path):
    (tmp_path / "ln").symlink_to(tmp_path / "gone")
    for led in (tmp_path / "ln" / "c.jsonl", tmp_path / "ln" / "deep" / "er" / "c.jsonl"):
        for mode in (None, "1"):
            p = run("status", "--json", ledger=led, mode=mode)
            assert p.returncode == 3 and p.stdout == "" and "broken symlink" in p.stderr, (led, mode, p.stderr)
    p = run("claim", "--task-id", "a", "--owner", "o", ledger=tmp_path / "ln" / "c.jsonl", mode="1")
    assert p.returncode != 0 and not (tmp_path / "gone").exists()
    # symlink loop is also an unresolvable hidden ancestor
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    assert run("status", "--json", ledger=tmp_path / "loop" / "c.jsonl").returncode == 3


def test_valid_ancestor_symlink_and_clean_absent_dirs_are_absent(tmp_path):
    real = tmp_path / "real"; real.mkdir()
    (tmp_path / "ok").symlink_to(real)  # like /tmp -> /private/tmp
    for led in (tmp_path / "ok" / "c.jsonl", tmp_path / "ok" / "sub" / "c.jsonl",
                tmp_path / "absent" / "a" / "b" / "c.jsonl"):
        p = run("status", "--json", ledger=led)
        assert p.returncode == 0 and json.loads(p.stdout) == {"claims": []}, (led, p.stderr)
    # and writes through a valid symlink still work
    assert run("claim", "--task-id", "a", "--owner", "o", ledger=tmp_path / "ok" / "sub" / "c.jsonl").returncode == 0
    assert (real / "sub" / "c.jsonl").exists()


def _fake_git(tmp_path, body):
    b = tmp_path / "fakebin"; b.mkdir(exist_ok=True)
    g = b / "git"
    g.write_text("#!/bin/bash\n" + body + "\n"); g.chmod(0o755)
    return b


def _cli_default(tmp_path, fakebin, *a, cwd):
    env = dict(os.environ, PATH=f"{fakebin}:{os.environ['PATH']}")
    for k in ("SM_CLAIM_LEDGER", "SM_LOOP_STATE", "SM_TEAM_MODE"):
        env.pop(k, None)
    return subprocess.run([sys.executable, str(CLI), *a], cwd=cwd, env=env, capture_output=True, text=True)


OLD_GIT = ('if [ "$1 $2" = "rev-parse --path-format=absolute" ]; then echo "$2"; echo "$3"; echo ".git"; exit 0; fi\n'
           'if [ "$*" = "rev-parse --git-common-dir" ]; then echo ".git"; exit 0; fi\nexit 1')


def test_old_git_echoing_path_format_rc0_retries_plain(tmp_path):
    repo = tmp_path / "r"; (repo / ".git").mkdir(parents=True)
    fb = _fake_git(tmp_path, OLD_GIT)
    p = _cli_default(tmp_path, fb, "claim", "--task-id", "a", "--owner", "o", cwd=repo)
    assert p.returncode == 0 and "WARNING" not in p.stderr, p.stderr
    assert (repo / ".secondmate" / "claims.jsonl").exists()
    assert not (repo / "--path-format=absolute").exists()
    assert json.loads(_cli_default(tmp_path, fb, "status", "--json", cwd=repo).stdout)["claims"][0]["task_id"] == "a"


def test_old_git_nonzero_rc_still_retries_plain(tmp_path):
    repo = tmp_path / "r"; (repo / ".git").mkdir(parents=True)
    fb = _fake_git(tmp_path, 'if [ "$*" = "rev-parse --git-common-dir" ]; then echo ".git"; exit 0; fi\nexit 129')
    assert _cli_default(tmp_path, fb, "claim", "--task-id", "a", "--owner", "o", cwd=repo).returncode == 0
    assert (repo / ".secondmate" / "claims.jsonl").exists()


@pytest.mark.parametrize("body", [
    'echo "--path-format=absolute"; exit 0',                          # echoed option only, no dir
    'echo ".git"; exit 0',                                            # names a non-directory (a file)
    'echo "/nonexistent/fake/.git"; exit 0',                          # absolute but missing
    'echo ""; exit 0',
    'printf "a\\nb\\n"; exit 0',
])
def test_fake_common_dir_is_not_a_valid_empty_ledger(tmp_path, body):
    cwd = tmp_path / "w"; cwd.mkdir()
    (cwd / ".git").write_text("gitdir: elsewhere")  # a FILE, never a directory
    fb = _fake_git(tmp_path, body)
    # non-team: loud CWD-relative fallback, never the fake anchor
    p = _cli_default(tmp_path, fb, "status", cwd=cwd)
    assert "WARNING" in p.stderr
    assert not (cwd / ".git" / ".secondmate").exists()
    # structured reader and team mode: UNKNOWN
    p = _cli_default(tmp_path, fb, "status", "--json", cwd=cwd)
    assert p.returncode == 3 and p.stdout == ""
    env_team = dict(os.environ, PATH=f"{fb}:{os.environ['PATH']}", SM_TEAM_MODE="1")
    env_team.pop("SM_CLAIM_LEDGER", None); env_team.pop("SM_LOOP_STATE", None)
    p = subprocess.run([sys.executable, str(CLI), "claim", "--task-id", "a", "--owner", "o"], cwd=cwd,
                       env=env_team, capture_output=True, text=True)
    assert p.returncode == 3
    assert not (cwd / ".secondmate").exists()


def test_real_git_bare_and_submodule_semantics_preserved(tmp_path):
    # real git: bare repo anchors AT the common dir; normal repo at the .git parent
    bare = tmp_path / "b.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    assert _cli_default(tmp_path, tmp_path, "claim", "--task-id", "a", "--owner", "o", cwd=bare).returncode == 0
    assert (bare / ".secondmate" / "claims.jsonl").exists()
    sub = tmp_path / "sup" / ".git" / "modules" / "m"; sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", str(sub)], check=True)
    assert _cli_default(tmp_path, tmp_path, "claim", "--task-id", "a", "--owner", "o", cwd=sub).returncode == 0
    assert (sub / ".secondmate" / "claims.jsonl").exists()
    assert not (tmp_path / "sup" / ".git" / "modules" / ".secondmate").exists()
