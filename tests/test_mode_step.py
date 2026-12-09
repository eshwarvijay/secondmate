import json, os, pathlib, subprocess
import pytest
import yaml
from conftest import ROOT, load

WF = yaml.safe_load(ROOT.joinpath(".github", "workflows", "reusable-review.yml").read_text())
STEP = next(s for s in WF["jobs"]["review"]["steps"] if s.get("name") == "Select review mode")
A = load("review-attestation")
KEY = "PROJ-1"


def git(d, *a): return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()


def commit(d, path, content="x\n"):
    d.joinpath(path).parent.mkdir(parents=True, exist_ok=True); d.joinpath(path).write_text(content); git(d, "add", path); git(d, "commit", "-qm", path)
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


def put(d, value, name="a.json"):
    p = d.joinpath("audit", "reviews", name); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(value if isinstance(value, str) else json.dumps(value)); return p


def mode(d, key=KEY, prior="0"):
    script = STEP["run"].replace("${{ steps.context.outputs.jira_key }}", key).replace("${{ steps.prior.outputs.prior_version }}", prior)
    assert "${{" not in script
    out = d.joinpath("out.txt"); out.write_text("")
    r = subprocess.run(["bash", "-e", "-c", script], cwd=d, env={**os.environ, "GITHUB_OUTPUT": str(out)}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return dict(l.split("=", 1) for l in out.read_text().splitlines())


def test_covered_delta_and_sensitive(repo):
    c1 = commit(repo, "src/a.py"); put(repo, attestation(c1))
    assert mode(repo) == {"value": "secondmate-attestation-covered", "checked_sha": c1}
    commit(repo, "src/b.py"); assert mode(repo)["value"] == "secondmate-attestation-delta"
    commit(repo, ".github/x"); m = mode(repo); assert m["value"] == "full-ci-review-sensitive" and m["checked_sha"] == c1


@pytest.mark.parametrize("path", ["infra/a.tf", "terraform/m.tf", "pkg/auth/x.py", "config/secrets.yml", "my_credentials.json", "web/package-lock.json"])
def test_other_sensitive_paths_force_full(repo, path):
    c1 = commit(repo, "src/a.py"); put(repo, attestation(c1)); commit(repo, path)
    assert mode(repo)["value"] == "full-ci-review-sensitive"


def test_diverged_checked_sha_never_shortcuts(repo):
    base = commit(repo, "src/a.py")
    git(repo, "checkout", "-q", "-b", "alt"); diverged = commit(repo, "src/alt.py")
    git(repo, "checkout", "-q", "main"); commit(repo, "src/main.py")
    put(repo, attestation(diverged))
    assert mode(repo) == {"value": "full-ci-review", "checked_sha": ""}
    assert mode(repo, prior="2")["value"] == "incremental-ci-review"
    assert git(repo, "merge-base", "main", "alt") == base


def mutations():
    return {"schema_version": lambda v: v.update(schema_version=2), "bad_sha": lambda v: v.update(checked_sha="zz"),
            "verdict_fail": lambda v: v.update(verdict="fail"), "no_rounds": lambda v: v.update(review_rounds=[]),
            "bad_key_format": lambda v: v.update(jira_key="proj-1"), "missing_checker": lambda v: v.pop("checker"),
            "tests_not_list": lambda v: v.update(tests="x"), "no_reviewed_at": lambda v: v.pop("reviewed_at")}


@pytest.mark.parametrize("name", list(mutations()))
def test_attestation_failing_validate_never_shortcuts(repo, name):
    c1 = commit(repo, "src/a.py"); v = attestation(c1); mutations()[name](v)
    assert A.validate(v) != [] or name == "bad_key_format"
    put(repo, v)
    assert mode(repo)["value"] == "full-ci-review"
    commit(repo, "src/b.py"); assert mode(repo)["value"] == "full-ci-review" and mode(repo, prior="3")["value"] == "incremental-ci-review"


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", "null", ""])
def test_corrupt_attestation_never_shortcuts(repo, raw):
    commit(repo, "src/a.py"); put(repo, raw)
    assert mode(repo)["value"] == "full-ci-review"


def test_other_jira_key_is_ignored(repo):
    c1 = commit(repo, "src/a.py"); put(repo, attestation(c1, key="OTHR-9"))
    assert mode(repo) == {"value": "full-ci-review", "checked_sha": ""}
    put(repo, attestation(c1, key=KEY), name="mine.json")      # the key-matching one alone picks the mode
    assert mode(repo)["value"] == "secondmate-attestation-covered"


def test_no_audit_dir_and_prior_state(repo):
    commit(repo, "src/a.py")
    assert mode(repo)["value"] == "full-ci-review" and mode(repo, prior="1")["value"] == "incremental-ci-review"
