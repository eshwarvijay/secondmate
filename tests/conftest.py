import importlib.util, json, pathlib, subprocess, sys
import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIX = ROOT.joinpath("tests", "fixtures", "pr21-comments.json")
sys.path.insert(0, str(pathlib.Path(__file__).parent))


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT.joinpath("bin", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod


def run(script, *args, cwd=None, env=None):
    return subprocess.run([sys.executable, str(ROOT.joinpath("bin", script)), *map(str, args)],
                          capture_output=True, text=True, cwd=cwd, env=env)


@pytest.fixture
def gitrepo(tmp_path):
    d = tmp_path.joinpath("repo"); d.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    return d


def write_json(path, value):
    pathlib.Path(path).write_text(json.dumps(value), encoding="utf-8"); return path


def report(tmp, verdict="fail", findings=(), **extra):
    p = pathlib.Path(tmp).joinpath("checker.md")
    p.write_text("report\n```json\n" + json.dumps({"verdict": verdict, "findings": list(findings), **extra}) + "\n```\n", encoding="utf-8")
    return p


def render(tmp, rep, *extra, head="a" * 40, name="comment.md", strict=None):
    out = pathlib.Path(tmp).joinpath(name)
    if strict is None:   # default: a strict verdict.py result that agrees with the envelope
        v = json.loads(pathlib.Path(rep).read_text().split("```json")[-1].split("```")[0])["verdict"]
        strict = v if v in ("pass", "fail") else "error"
    r = run("pr-review-state.py", "render", "--repository", "o/r", "--pr", 5, "--head-sha", head, "--base-sha", "b" * 40,
            "--jira-key", "PROJ-1", "--mode", "full-ci-review", "--report", rep, "--check-url", "http://x", "--checker-verdict", strict, "--out", out, *extra)
    assert r.returncode == 0, r.stderr
    return out


def bot_comment(cid, body, login="github-actions[bot]", assoc="NONE", typ="Bot"):
    return {"id": cid, "user": {"login": login, "type": typ}, "author_association": assoc, "body": body,
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z", "html_url": f"http://c/{cid}"}
