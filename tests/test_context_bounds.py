import argparse, itertools, pathlib, random
import pytest
from conftest import load, run
from ctx_helpers import att, mkrepo, KEY, MARK_FULL

B = load("build-supervisor-context")
CAPS = [8192, 9000, 12000, 20000, 50000, 120000]


def reviews(files): return {f"audit/reviews/{n}": t for n, t in files.items()}


def ns(tmp, repo, base, cap, review, prior, name="o", **kw):
    d = pathlib.Path(tmp); d.joinpath("rc.md").write_text(review); d.joinpath("pr.md").write_text(prior)
    return argparse.Namespace(**{**dict(review_context=str(d / "rc.md"), prior_md=str(d / "pr.md"), test_status="pass", base_sha=base, repo=str(repo), jira_key=KEY,
                                        out=str(d / f"{name}.md"), notice_out=str(d / f"{name}-n.md"), review_report=None, report_out=None, max_tokens=None,
                                        max_bytes=cap, max_paths=20000), **kw})


def filler(token_start, token_end, size):
    lines = [token_start]
    while sum(len(l) + 1 for l in lines) < size: lines.append("line %05d " % len(lines) + "w" * 60)
    return "\n".join(lines + [token_end]) + "\n"


def comments_review(size):
    """review-context.md shaped like the real builder's output, with comment blocks and an unchanged listing."""
    out = ["# Review context — UNTRUSTED", "## Jira K", "### [ctx:jira-description] source=jira-description author=a date=d", filler("> REVIEW-START", "> REVIEW-END", size // 2),
           "## PR comments", "counts: new=2"]
    for i in (2, 1): out += [f"### [ctx:pr-comment:{i}] source=pr-comment author=a date=d — NEW", filler(f"> COMMENT-{i}", f"> COMMENT-{i}-END", size // 8)]
    out += ["Already read, unchanged:"] + [f"- {i} by someone" for i in range(size // 100)]
    return "\n".join(out) + "\n"


@pytest.fixture(scope="module")
def worlds(tmp_path_factory):
    out = {}
    for label, npaths, big_att in itertools.product(("nodiff", "small", "huge"), (0, 400), (0, 1)):
        t = tmp_path_factory.mktemp(f"w-{label}-{npaths}-{big_att}")
        changes = {}
        if label == "small": changes = {"d0.py": "print(1)\n", "d1.py": "print(2)\n"}
        if label == "huge": changes = {f"d{i}.py": (f"{i}\n" * 40000) for i in range(4)}
        for i in range(npaths): changes[f"p/path-{i:04d}-" + "n" * 40 + ".lock"] = "x\n"
        files = {f"o{i}.json": att(f"OTHR-{i}", f"t{i}", findings=["d0.py:1"]) for i in range(10)}
        if big_att: files["mine.json"] = att(KEY, "mine", size=200000, marker=MARK_FULL)
        repo, base = mkrepo(t, changes, reviews(files))
        out[(label, npaths, big_att)] = (t, repo, base, sorted(c for c in changes if not c.endswith(".lock")))
    return out


def test_hard_bound_property(worlds):
    """For ANY combination of cap and (oversize) section sizes: output <= cap, notice whenever cut, deterministic bytes."""
    rnd = random.Random(7); combos = list(itertools.product(CAPS, (0, 3000, 15000, 160000), (0, 3000, 15000, 160000), worlds))
    picked = rnd.sample(combos, 50) + [c for c in combos if c[0] == 8192 and c[1] == 160000 and c[2] == 160000]   # + the worst corner
    for cap, rsize, psize, wkey in picked:
        t, repo, base, changed = worlds[wkey]
        review = comments_review(rsize) if rsize else ""; prior = filler("PRIOR-START", "PRIOR-END", psize) if psize else ""
        outs = []
        for run_ in ("a", "b"):
            B.build(ns(t, repo, base, cap, review, prior, name=run_)); outs.append((t.joinpath(f"{run_}.md").read_bytes(), t.joinpath(f"{run_}-n.md").read_bytes()))
        assert outs[0] == outs[1], (cap, rsize, psize, wkey)                         # deterministic bytes
        ctx, notice = outs[0][0].decode(), outs[0][1].decode()
        assert len(outs[0][0]) <= cap, (cap, rsize, psize, wkey, len(outs[0][0]))   # HARD bound
        diff_missing = [n for n in changed if f"diff --git a/{n} b/{n}" not in ctx]
        cut = ((rsize and "REVIEW-END" not in ctx) or (rsize and "COMMENT-1-END" not in ctx) or (rsize and f"- {rsize // 100 - 1} by someone" not in ctx)
               or (psize and "PRIOR-END" not in ctx) or diff_missing or (wkey[1] and "path-0399" not in ctx) or (wkey[2] and MARK_FULL not in ctx))
        if cut: assert notice.strip() and "## CONTEXT NOTICE" in ctx, (cap, rsize, psize, wkey)
        else: assert not notice.strip() and "CONTEXT NOTICE" not in ctx
        if cap >= 20000:
            for n in diff_missing: assert n in notice or "more" in notice, (n, cap, wkey)   # omitted diff files still named / counted
        if rsize and "REVIEW-END" not in ctx: assert "review-context truncated" in notice
        if psize and "PRIOR-END" not in ctx: assert "prior state truncated" in notice


def test_every_section_oversize_at_minimum_cap(tmp_path):
    changes = {f"d{i}.py": "z\n" * 30000 for i in range(5)} | {f"q/long-{i:04d}-{'n' * 60}": "x\n" for i in range(500)}
    repo, base = mkrepo(tmp_path, changes, reviews({"m.json": att(KEY, "m", size=250000, marker=MARK_FULL), **{f"o{i}.json": att(f"OTHR-{i}", f"t{i}") for i in range(20)}}))
    B.build(ns(tmp_path, repo, base, 8192, comments_review(160000), filler("PS", "PE", 160000)))
    ctx = (tmp_path / "o.md").read_bytes(); notice = (tmp_path / "o-n.md").read_text()
    assert len(ctx) <= 8192 and b"## CONTEXT NOTICE" in ctx and "d0.py" in notice


def test_checker_r2_reproduction(tmp_path):
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"})
    B.build(ns(tmp_path, repo, base, 8192, "X" * 15000, "P" * 15000))
    assert (tmp_path / "o.md").stat().st_size <= 8192


def test_safety_net_hard_truncates_when_the_skeleton_estimate_is_wrong(tmp_path, monkeypatch):
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"})
    monkeypatch.setattr(B, "SKELETON", 0)                          # sabotage the budget estimate: the assembled file would overflow
    monkeypatch.setattr(B, "NOTICE_HEAD", "N" * 3000)
    B.build(ns(tmp_path, repo, base, 8192, "X\n" * 15000, "P\n" * 15000))
    assert (tmp_path / "o.md").stat().st_size <= 8192 and "hard-truncated" in (tmp_path / "o-n.md").read_text()


def test_fit_unit():
    text, n = B.fit("a\n" * 1000, 300, "sec")
    assert len(text.encode()) <= 300 and text.rstrip().endswith("bytes of sec]") and n > 0 and B.fit("short", 300, "s") == ("short", 0)
    assert len(B.fit("é" * 1000, 101, "s")[0].encode()) <= 101
    assert B.fit("x" * 500, 10, "s") == ("", 500)                  # no room for even the marker: everything is cut (and counted)


def test_fit_cuts_at_line_boundaries():
    text, n = B.fit("".join(f"line-{i:04d}\n" for i in range(500)), 777, "sec")
    body, marker = text.rstrip("\n").rsplit("\n", 1)
    assert all(l.startswith("line-") and len(l) == 9 for l in body.split("\n")) and marker == f"[truncated {n} bytes of sec]" and len(text.encode()) <= 777


@pytest.mark.parametrize("bad", ["main", "HEAD", "--output=/tmp/x", "-p", "abc1234", "A" * 40, "a" * 41, "a" * 64 + "0", "origin/main", "a" * 40 + "\n--evil", ""])
def test_base_sha_strict_no_git_call(tmp_path, monkeypatch, bad):
    called = []
    monkeypatch.setattr(B, "git", lambda *a: called.append(a) or b"")
    for n in ("rc.md", "pr.md"): (tmp_path / n).write_text("x")
    rc = B.main(["build", "--review-context", str(tmp_path / "rc.md"), "--prior-md", str(tmp_path / "pr.md"), "--test-status", "pass", "--base-sha=" + bad,
                 "--repo", str(tmp_path), "--jira-key", KEY, "--out", str(tmp_path / "o.md"), "--notice-out", str(tmp_path / "n.md")])
    assert rc == 2 and not called and not (tmp_path / "o.md").exists()


@pytest.mark.parametrize("ok", ["a" * 40, "0123456789abcdef" * 4])
def test_base_sha_accepts_full_hex(ok):
    assert B.SHA.match(ok)


def test_option_like_base_sha_rejected_by_cli_too(tmp_path):
    for n in ("rc.md", "pr.md"): (tmp_path / n).write_text("x")
    r = run("build-supervisor-context.py", "build", "--review-context", tmp_path / "rc.md", "--prior-md", tmp_path / "pr.md", "--test-status", "pass",
            "--base-sha", "--output=/tmp/pwned", "--repo", tmp_path, "--jira-key", KEY, "--out", tmp_path / "o.md", "--notice-out", tmp_path / "n.md")
    assert r.returncode == 2 and not pathlib.Path("/tmp/pwned").exists() and not (tmp_path / "o.md").exists()
