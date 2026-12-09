import json, os, pathlib, subprocess
import pytest
import yaml
from conftest import ROOT, load
from ctx_helpers import put_files

WF = yaml.safe_load(ROOT.joinpath(".github", "workflows", "reusable-review.yml").read_text())
STEP = next(s for s in WF["jobs"]["review"]["steps"] if s.get("name") == "Select review mode")
A = load("review-attestation")
KEY = "PROJ-1"


def git(d, *a): return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()


def commit(d, path, content="x\n"):
    put_files(d, {path: content}); git(d, "commit", "-qm", path)
    return git(d, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    d = tmp_path.joinpath("w"); d.mkdir(); git(d, "init", "-q", "-b", "main")
    tools = d.joinpath(".secondmate-tools", "bin"); tools.mkdir(parents=True)
    tools.joinpath("review-attestation.py").symlink_to(ROOT.joinpath("bin", "review-attestation.py"))
    d.joinpath(".gitignore").write_text(".secondmate-tools/\nout.txt\n"); git(d, "add", ".gitignore"); git(d, "commit", "-qm", "ignore")
    return d


def attestation(checked, key=KEY):
    v = {"schema_version": 1, "task_id": "t", "jira_key": key, "base_sha": checked, "checked_sha": checked, "verdict": "pass",
         "checker": {"harness": "pi", "provider": "p", "model": "m"},
         "review_rounds": [{"number": 1, "verdict": "pass", "findings": [], "diagnostic": "", "lens_coverage": {}}], "tests": [], "reviewed_at": "2026-01-01T00:00:00Z"}
    assert A.validate(v) == []
    return v


def as_base(d, value, name="a.json"):
    """Commit the attestation into audit/reviews/ and return that commit: the PR's BASE commit."""
    return commit(d, f"audit/reviews/{name}", value if isinstance(value, str) else json.dumps(value))


def mode(d, base, key=KEY, prior="0"):
    script = (STEP["run"].replace("${{ steps.context.outputs.jira_key }}", key).replace("${{ steps.prior.outputs.prior_version }}", prior)
              .replace("${{ steps.context.outputs.base_sha }}", base))
    assert "${{" not in script
    out = d.joinpath("out.txt"); out.write_text("")
    r = subprocess.run(["bash", "-e", "-c", script], cwd=d, env={**os.environ, "GITHUB_OUTPUT": str(out)}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return dict(l.split("=", 1) for l in out.read_text().splitlines())


def test_covered_delta_and_sensitive(repo):
    c1 = commit(repo, "src/a.py"); base = as_base(repo, attestation(c1))
    assert mode(repo, base) == {"value": "secondmate-attestation-covered", "checked_sha": c1}      # nothing but the attestation record changed since
    commit(repo, "src/b.py"); assert mode(repo, base)["value"] == "secondmate-attestation-delta"   # a PR commit on top of the base
    commit(repo, ".github/x"); m = mode(repo, base); assert m["value"] == "full-ci-review-sensitive" and m["checked_sha"] == c1


@pytest.mark.parametrize("path", ["infra/a.tf", "terraform/m.tf", "pkg/auth/x.py", "config/secrets.yml", "my_credentials.json", "web/package-lock.json"])
def test_other_sensitive_paths_force_full(repo, path):
    c1 = commit(repo, "src/a.py"); base = as_base(repo, attestation(c1)); commit(repo, path)
    assert mode(repo, base)["value"] == "full-ci-review-sensitive"


def test_diverged_checked_sha_never_shortcuts(repo):
    c0 = commit(repo, "src/a.py")
    git(repo, "checkout", "-q", "-b", "alt"); diverged = commit(repo, "src/alt.py")
    git(repo, "checkout", "-q", "main"); as_base(repo, attestation(diverged)); base = git(repo, "rev-parse", "HEAD")
    commit(repo, "src/main.py")
    assert mode(repo, base) == {"value": "full-ci-review", "checked_sha": ""}
    assert mode(repo, base, prior="2")["value"] == "incremental-ci-review"
    assert git(repo, "merge-base", "main", "alt") == c0


def mutations():
    return {"schema_version": lambda v: v.update(schema_version=2), "bad_sha": lambda v: v.update(checked_sha="zz"),
            "verdict_fail": lambda v: v.update(verdict="fail"), "no_rounds": lambda v: v.update(review_rounds=[]),
            "bad_key_format": lambda v: v.update(jira_key="proj-1"), "missing_checker": lambda v: v.pop("checker"),
            "tests_not_list": lambda v: v.update(tests="x"), "no_reviewed_at": lambda v: v.pop("reviewed_at")}


@pytest.mark.parametrize("name", list(mutations()))
def test_attestation_failing_validate_never_shortcuts(repo, name):
    c1 = commit(repo, "src/a.py"); v = attestation(c1); mutations()[name](v)
    assert A.validate(v) != [] or name == "bad_key_format"
    base = as_base(repo, v)
    assert mode(repo, base)["value"] == "full-ci-review"
    commit(repo, "src/b.py"); assert mode(repo, base)["value"] == "full-ci-review" and mode(repo, base, prior="3")["value"] == "incremental-ci-review"


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", "null", ""])
def test_corrupt_attestation_never_shortcuts(repo, raw):
    commit(repo, "src/a.py"); base = as_base(repo, raw)
    assert mode(repo, base)["value"] == "full-ci-review"


def test_other_jira_key_is_ignored(repo):
    c1 = commit(repo, "src/a.py"); as_base(repo, attestation(c1, key="OTHR-9"))
    base = as_base(repo, attestation(c1, key="OTHR-9"), name="b.json")
    assert mode(repo, base) == {"value": "full-ci-review", "checked_sha": ""}
    base = as_base(repo, attestation(c1, key=KEY), name="mine.json")        # the key-matching one alone picks the mode
    assert mode(repo, base)["value"] == "secondmate-attestation-covered"


def test_attestation_only_in_the_pr_head_gives_a_full_review(repo):
    """A PR must not shorten its own review by attesting an earlier SHA of its own branch."""
    c1 = commit(repo, "src/a.py"); base = commit(repo, "src/base.py")       # the base has no attestation
    commit(repo, "src/b.py"); commit(repo, "audit/reviews/pr.json", json.dumps(attestation(c1)))      # ...the PR adds one for c1 (a valid ancestor)
    assert mode(repo, base) == {"value": "full-ci-review", "checked_sha": ""} and mode(repo, base, prior="2")["value"] == "incremental-ci-review"
    repo.joinpath("audit", "reviews", "wt.json").write_text(json.dumps(attestation(c1)))              # and an untracked working-tree file is ignored as well
    assert mode(repo, base)["value"] == "full-ci-review"


def test_pr_cannot_alter_the_attestation_the_base_provides(repo):
    c1 = commit(repo, "src/a.py"); c2 = commit(repo, "src/b.py"); base = as_base(repo, attestation(c1), name="a.json")
    commit(repo, "src/c.py"); commit(repo, "audit/reviews/a.json", json.dumps(attestation(c2)))        # the PR rewrites a.json to attest a later sha
    m = mode(repo, base)
    assert m["value"] == "secondmate-attestation-delta" and m["checked_sha"] == c1                      # the base version (c1) still decides


@pytest.mark.parametrize("kind", ["file-symlink", "relative-symlink", "chain", "dir-symlink-reviews", "dir-symlink-audit", "submodule", "json-text-symlink"])
def test_symlink_and_non_regular_entries_in_the_base_never_shortcut(repo, kind):
    c1 = commit(repo, "src/a.py"); valid = json.dumps(attestation(c1)); commit(repo, "docs/att.json", valid); commit(repo, "docs/reviews/a.json", valid)
    if kind == "file-symlink": put_files(repo, {"audit/reviews/a.json": ("symlink", "../../docs/att.json")})
    if kind == "relative-symlink": put_files(repo, {"audit/reviews/b.json": ("symlink", "../../docs/att.json"), "audit/reviews/a.json": ("symlink", "b.json")})
    if kind == "chain": put_files(repo, {"audit/reviews/c.json": ("symlink", "../../docs/att.json"), "audit/reviews/b.json": ("symlink", "c.json"), "audit/reviews/a.json": ("symlink", "b.json")})
    if kind == "dir-symlink-reviews": put_files(repo, {"audit/reviews": ("symlink", "../docs/reviews")})
    if kind == "dir-symlink-audit": put_files(repo, {"audit": ("symlink", "docs")})
    if kind == "submodule": put_files(repo, {"audit/reviews/a.json": ("submodule", c1)})
    if kind == "json-text-symlink": put_files(repo, {"audit/reviews/a.json": ("symlink", json.dumps(attestation(c1), separators=(",", ":")))})   # blob text = valid attestation JSON
    git(repo, "commit", "-qm", "base"); base = git(repo, "rev-parse", "HEAD")
    # (a naive filesystem reader would follow these and find a valid, key-matching, ancestor attestation)
    assert mode(repo, base) == {"value": "full-ci-review", "checked_sha": ""}
    assert mode(repo, base, prior="1")["value"] == "incremental-ci-review"


def test_regular_attestation_still_works_next_to_a_symlink_entry(repo):
    c1 = commit(repo, "src/a.py"); put_files(repo, {"audit/reviews/a-link.json": ("symlink", "../../src/a.py")}); git(repo, "commit", "-qm", "link")
    base = as_base(repo, attestation(c1), name="z-real.json")
    assert mode(repo, base)["value"] == "secondmate-attestation-covered"


@pytest.mark.parametrize("name", [".hidden.json", "a b.json", "-x.json", "semi;colon.json", "nested.json.bak"])
def test_unsafe_or_odd_names_never_shortcut(repo, name):
    c1 = commit(repo, "src/a.py"); base = as_base(repo, attestation(c1), name=name)                    # a valid, key-matching attestation under an unsafe name
    assert mode(repo, base)["value"] == "full-ci-review"


ODD = ["a\tb.json", "a\nb.json", "é.json", "x$(touch PWNED).json", "`touch PWNED`.json", "a'b.json", 'a"b.json', "a;b.json", "$IFS.json", "a|b.json", "-rf.json", "..json"]


@pytest.mark.parametrize("name", ODD)
def test_odd_filenames_in_the_base_tree_never_shortcut_or_execute(repo, name):
    c1 = commit(repo, "src/a.py"); base = as_base(repo, attestation(c1), name=name)                  # valid, key-matching content under a hostile file name
    assert mode(repo, base) == {"value": "full-ci-review", "checked_sha": ""}
    assert not repo.joinpath("PWNED").exists() and not list(repo.glob("PWNED*"))


def test_odd_filenames_do_not_disturb_a_good_attestation(repo):
    c1 = commit(repo, "src/a.py")
    for n in ODD: as_base(repo, attestation(c1, key="OTHR-9"), name=n)
    base = as_base(repo, attestation(c1), name="good.json")
    assert mode(repo, base) == {"value": "secondmate-attestation-covered", "checked_sha": c1} and not list(repo.glob("PWNED*"))


def test_bad_base_sha_means_no_attestation(repo):
    c1 = commit(repo, "src/a.py"); as_base(repo, attestation(c1))
    for bad in ("", "main", "--help", "abc"):
        assert mode(repo, bad)["value"] == "full-ci-review"


def test_no_audit_dir_and_prior_state(repo):
    base = commit(repo, "src/a.py")
    assert mode(repo, base)["value"] == "full-ci-review" and mode(repo, base, prior="1")["value"] == "incremental-ci-review"
