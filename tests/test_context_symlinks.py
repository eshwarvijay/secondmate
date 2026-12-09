import json, os, pathlib, subprocess
import pytest
from conftest import run
from test_supervisor_context import att, attdir, build as ctx_build, mkrepo, text, KEY
from test_mode_step import repo as wrepo, attestation, commit, mode, put, git as wgit   # noqa: F401  (wrepo = the mode-step workspace fixture)

CANARY = "CANARY-OUTSIDE-9f3a7c"


def outside(tmp_path, key=KEY):
    o = tmp_path.joinpath("outside"); o.mkdir()
    f = o.joinpath("secret.json"); f.write_text(att(key, "outside", marker=CANARY)); return o, f


def scan(tmp_path, repo, base, r, out, notice):
    blob = "\n".join([r.stdout, r.stderr, text(out), text(notice)])
    assert r.returncode == 0, r.stderr
    assert CANARY not in blob
    return blob


def test_file_symlink_to_outside_attestation_is_not_read(tmp_path):
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"}); o, f = outside(tmp_path)
    attdir(repo, {"real.json": att(KEY, "real", marker="REAL-MARK")}); rv = repo / "audit" / "reviews"
    (rv / "leak.json").symlink_to(f)
    r, out, notice = ctx_build(tmp_path, repo, base)
    blob = scan(tmp_path, repo, base, r, out, notice)
    assert "skipped_non_regular=1" in r.stdout and "skipped_non_regular=1" in text(notice) and "leak.json" not in blob
    assert text(out).count("REAL-MARK") == 1 and "attest_full=1" in r.stdout


def test_symlink_chain_dir_symlink_fifo_and_inside_alias(tmp_path):
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"}); o, f = outside(tmp_path)
    attdir(repo, {"real.json": att(KEY, "real", marker="REAL-MARK")}); rv = repo / "audit" / "reviews"
    (rv / "l2.json").symlink_to(f); (rv / "l1.json").symlink_to(rv / "l2.json")       # chain, both ends symlinks
    (rv / "alias.json").symlink_to(rv / "real.json")                                  # symlink pointing INSIDE to another attestation
    (rv / "relalias.json").symlink_to("real.json")
    (rv / "d.json").mkdir(); os.mkfifo(rv / "pipe.json")                              # directory + FIFO named *.json (must not block)
    (rv / "dirlink.json").symlink_to(o, target_is_directory=True)
    r, out, notice = ctx_build(tmp_path, repo, base)
    scan(tmp_path, repo, base, r, out, notice)
    assert "skipped_non_regular=7" in r.stdout and "skipped_non_regular=7" in text(notice)
    assert text(out).count("REAL-MARK") == 1                                          # the alias never duplicates / replaces the real file


@pytest.mark.parametrize("which", ["reviews", "audit"])
def test_symlinked_audit_directories_are_not_followed(tmp_path, which):
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"}); o, f = outside(tmp_path)
    if which == "reviews":
        repo.joinpath("audit").mkdir(); (repo / "audit" / "reviews").symlink_to(o, target_is_directory=True)
    else:
        (o / "reviews").mkdir(); (o / "reviews" / "x.json").write_text(att(KEY, "x", marker=CANARY)); (repo / "audit").symlink_to(o, target_is_directory=True)
    r, out, notice = ctx_build(tmp_path, repo, base)
    scan(tmp_path, repo, base, r, out, notice)
    assert "skipped_non_regular=1" in r.stdout and "attest_full=0" in r.stdout


def test_hardlink_free_regular_files_still_work(tmp_path):
    repo, base = mkrepo(tmp_path, {}); attdir(repo, {"a.json": att(KEY, "a", marker="OK-MARK")})
    r, out, notice = ctx_build(tmp_path, repo, base)
    assert text(out).count("OK-MARK") == 1 and "skipped_non_regular=0" in r.stdout and text(notice) == ""


def test_file_count_and_size_limits(tmp_path):
    B = __import__("conftest").load("build-supervisor-context")
    repo, base = mkrepo(tmp_path, {}); attdir(repo, {"big.json": att(KEY, "big", size=300 * 1024, marker=CANARY)})
    r, out, notice = ctx_build(tmp_path, repo, base)
    assert CANARY not in text(out) and "- INVALID big.json" in text(out) and B.MAX_FILE == 256 * 1024


# ---- the real `Select review mode` step must not let a symlinked attestation pick a shortcut mode ----

def test_mode_step_ignores_symlinked_attestations(wrepo, tmp_path):
    c1 = commit(wrepo, "src/a.py"); valid = attestation(c1)
    o = tmp_path / "outside"; o.mkdir(); (o / "att.json").write_text(json.dumps(valid))
    rv = wrepo / "audit" / "reviews"; rv.mkdir(parents=True)
    (rv / "a.json").symlink_to(o / "att.json")                                        # file symlink to a valid, key-matching outside attestation
    assert mode(wrepo) == {"value": "full-ci-review", "checked_sha": ""}
    (rv / "b.json").symlink_to(rv / "c.json"); (rv / "c.json").symlink_to(o / "att.json")   # chain
    assert mode(wrepo)["value"] == "full-ci-review"
    commit(wrepo, "docs/att.json", json.dumps(valid))
    (rv / "d.json").symlink_to(wrepo / "docs" / "att.json")                           # symlink pointing inside the repo at a valid attestation
    assert mode(wrepo, prior="2")["value"] == "incremental-ci-review"


def test_mode_step_ignores_symlinked_directories(wrepo, tmp_path):
    c1 = commit(wrepo, "src/a.py"); o = tmp_path / "outside" / "reviews"; o.mkdir(parents=True); (o / "a.json").write_text(json.dumps(attestation(c1)))
    wrepo.joinpath("audit").mkdir(); wrepo.joinpath("audit", "reviews").symlink_to(o, target_is_directory=True)
    assert mode(wrepo)["value"] == "full-ci-review"
    wrepo.joinpath("audit", "reviews").unlink(); wrepo.joinpath("audit").rmdir()
    wrepo.joinpath("audit").symlink_to(tmp_path / "outside", target_is_directory=True)
    assert mode(wrepo)["value"] == "full-ci-review"


def test_mode_step_regular_attestation_still_works_next_to_a_symlink(wrepo, tmp_path):
    c1 = commit(wrepo, "src/a.py"); o = tmp_path / "o.json"; o.write_text("{}")
    put(wrepo, attestation(c1), name="z-real.json"); (wrepo / "audit" / "reviews" / "a-link.json").symlink_to(o)
    assert mode(wrepo)["value"] == "secondmate-attestation-covered"


def test_read_regular_rejects_paths_resolving_outside_the_root(tmp_path):
    B = __import__("conftest").load("build-supervisor-context")
    real, other = tmp_path.joinpath("real"), tmp_path.joinpath("other"); real.mkdir(); other.mkdir()
    other.joinpath("x.json").write_text("{}"); real.joinpath("x.json").write_text("{}")
    assert B.read_regular(str(real.joinpath("x.json")), os.path.realpath(real)) == b"{}"
    assert B.read_regular(str(real.joinpath("x.json")), os.path.realpath(other)) is None     # regular file, but not inside the expected root
    link = tmp_path.joinpath("linkdir"); link.symlink_to(other, target_is_directory=True)
    assert B.read_regular(str(link.joinpath("x.json")), os.path.realpath(real)) is None      # reached through a symlinked parent directory
