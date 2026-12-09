import json, pathlib
import pytest
from conftest import load
from ctx_helpers import att, build, mkrepo, text, KEY, MARK_FULL

B = load("build-supervisor-context")
CANARY = "CANARY-OUTSIDE-9f3a7c"


def reviews(files): return {f"audit/reviews/{n}": t for n, t in files.items()}


def outside(tmp_path):
    o = tmp_path.joinpath("outside"); o.mkdir()
    f = o.joinpath("secret.json"); f.write_text(att(KEY, "outside", marker=CANARY)); return o, f


def check(tmp_path, repo, base, **kw):
    r, out, notice = build(tmp_path, repo, base, **kw)
    assert r.returncode == 0, r.stderr
    ctx = text(out)
    assert CANARY not in "\n".join([r.stdout, r.stderr, ctx.split("\n## Current diff")[0], text(notice)])   # (the PR's own diff may show its own files)
    return r, ctx, text(notice)


def test_symlink_entries_in_the_base_tree_are_rejected_and_counted(tmp_path):
    o, f = outside(tmp_path)
    inside = reviews({"real.json": att(KEY, "real", marker="REAL-MARK")})
    base_files = {**inside, "audit/reviews/leak.json": ("symlink", str(f)),                      # absolute link to an outside valid attestation
                  "audit/reviews/rel.json": ("symlink", "real.json"), "audit/reviews/up.json": ("symlink", "../../../outside/secret.json"),
                  "audit/reviews/chain.json": ("symlink", "rel.json"),
                  "audit/reviews/sub.json": ("submodule", "a" * 40),                              # gitlink (mode 160000)
                  "audit/reviews/tree.json/inner.json": att(KEY, "inner", marker=CANARY),        # a TREE named *.json
                  "audit/reviews/.hidden.json": "{}", "audit/reviews/bad name.json": "{}"}        # names outside the safe pattern
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"}, base_files)
    r, ctx, note = check(tmp_path, repo, base)
    assert "skipped_non_regular=8" in r.stdout and "skipped_non_regular=8" in note
    assert ctx.count("REAL-MARK") == 1 and "attest_full=1" in r.stdout          # the regular blob only, once
    assert "leak.json" not in ctx + note and "sub.json" not in ctx + note       # entries are counted, never named or read


@pytest.mark.parametrize("which", ["reviews", "audit"])
def test_symlinked_audit_directories_in_base_are_not_followed(tmp_path, which):
    if which == "reviews": base_files = {"audit/reviews": ("symlink", "../docs-reviews"), "docs-reviews/x.json": att(KEY, "x", marker=CANARY)}
    else: base_files = {"audit": ("symlink", "docs-audit"), "docs-audit/reviews/x.json": att(KEY, "x", marker=CANARY)}
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"}, base_files)
    r, ctx, note = check(tmp_path, repo, base)
    assert "skipped_non_regular=1" in r.stdout and "attest_full=0" in r.stdout and MARK_FULL not in ctx


def test_pr_head_only_attestation_is_never_used(tmp_path):
    base_files = reviews({"base.json": att("OTHR-1", "base", marker="BASE-MARK")})
    repo, base = mkrepo(tmp_path, {"audit/reviews/pr.json": att(KEY, "pr", marker=CANARY), "f.py": "x\n"}, base_files)
    (repo / "audit" / "reviews" / "untracked.json").write_text(att(KEY, "untracked", marker=CANARY))     # working tree files are ignored too
    r, ctx, note = check(tmp_path, repo, base)
    assert "attest_full=0" in r.stdout and "BASE-MARK" not in ctx and "- base OTHR-1 pass" in ctx and "ctx:attestation:pr]" not in ctx


def test_pr_cannot_replace_a_base_attestation(tmp_path):
    repo, base = mkrepo(tmp_path, {"audit/reviews/m.json": att(KEY, "m", marker=CANARY, checked="d" * 40)}, reviews({"m.json": att(KEY, "m", marker=MARK_FULL)}))
    r, ctx, note = check(tmp_path, repo, base)
    attest = ctx.split("\n## Current diff")[0]
    assert attest.count(MARK_FULL) == 1 and "dddddddddddd" not in attest             # the base version, not the PR's rewrite


def test_oversize_and_file_count_limits(tmp_path, monkeypatch):
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"}, reviews({"big.json": att(KEY, "big", size=300 * 1024, marker=CANARY), "ok.json": att("OTHR-1", "ok")}))
    r, ctx, note = check(tmp_path, repo, base)
    assert "- INVALID big.json" in ctx and "- ok OTHR-1 pass" in ctx and B.MAX_FILE == 256 * 1024
    repo2, base2 = mkrepo(tmp_path, {}, reviews({f"o{i}.json": att(f"OTHR-{i}", f"t{i}") for i in range(5)}), name="r2")
    monkeypatch.setattr(B, "MAX_FILES", 3)
    items, skipped, beyond = B.base_attestations(repo2, base2, KEY)
    assert len(items) == 3 and beyond == 2 and skipped == 0


def test_regular_attestation_next_to_symlink_still_used(tmp_path):
    o, f = outside(tmp_path)
    repo, base = mkrepo(tmp_path, {}, {**reviews({"a.json": att(KEY, "a", marker="OK-MARK")}), "audit/reviews/z.json": ("symlink", str(f))})
    r, ctx, note = check(tmp_path, repo, base)
    assert ctx.count("OK-MARK") == 1 and "skipped_non_regular=1" in r.stdout


def test_no_audit_dir_in_base_is_fine(tmp_path):
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"})
    r, ctx, note = check(tmp_path, repo, base)
    assert "attest_full=0" in r.stdout and "skipped_non_regular=0" in r.stdout and note == ""


def test_symlink_whose_target_text_is_valid_attestation_json_is_still_rejected(tmp_path):
    """A symlink blob stores its TARGET STRING; a target that happens to be valid JSON must not be parsed as an attestation."""
    compact = json.dumps(json.loads(att(KEY, "sneaky", size=0, marker=CANARY)), separators=(",", ":"))
    assert "/" not in compact
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"}, {"audit/reviews/sneaky.json": ("symlink", compact), **reviews({"ok.json": att("OTHR-1", "ok")})})
    r, ctx, note = check(tmp_path, repo, base)
    assert "skipped_non_regular=1" in r.stdout and "attest_full=0" in r.stdout and "sneaky" not in ctx


def test_regular_blobs_with_unsafe_names_are_rejected(tmp_path):
    repo, base = mkrepo(tmp_path, {"f.py": "x\n"}, {f"audit/reviews/{n}": att(KEY, "bad", marker=CANARY) for n in (".hidden.json", "a b.json", "-x.json", "semi;colon.json")})
    r, ctx, note = check(tmp_path, repo, base)
    assert "skipped_non_regular=4" in r.stdout and "attest_full=0" in r.stdout
