#!/usr/bin/env python3
# ponytail: pure-stdlib, no network, no writes -- read-only evidence for review/gate time.
"""scope-drift.py -- deterministic changed-paths-vs-allowlist check for scope review.

  scope-drift.py --worktree PATH --base REF (--allow PATTERN)... [--json]
  scope-drift.py selfcheck

WHAT IT IS: the review/gate-time half of scope discipline. It enumerates every path a task actually
changed and reports the ones NOT covered by an explicit allowed list of files/globs. It inspects BOTH
kinds of change, never just the committed diff:
  - committed:   git diff --no-renames --name-status <base> <head>  (endpoint diff, deliberately the
                 SAME two-endpoint semantics bin/verify-gate.sh's own "non-empty vs base" check uses,
                 so the gate and this report can never disagree about what "changed vs base" means;
                 with --no-renames a rename reports as its old path DELETED + new path ADDED, so both
                 sides get checked)
  - working tree: git status --porcelain -z  (staged, unstaged, UNTRACKED and uncommitted DELETIONS
                 alike -- an untracked file or an uncommitted deletion is scope drift just as much as
                 a committed edit is)

WHAT IT IS NOT, EXPLICITLY: an OS security sandbox, and not a claim that an allowed list *prevented*
anything. The allowlist is an ADVISORY DECLARATION compared against evidence after the fact; nothing
here constrains what a maker session can touch while it runs (runtime confinement is scope-guard.py's
separate, itself explicitly heuristic, job -- read its own "NOT a sandbox" disclaimer). A PASS from
this tool means "every changed path matched a declared rule", never "the session could not have
touched anything else".

MATCHING SEMANTICS (deterministic, documented, no fuzzy matching ever):
  - patterns are repo-relative, exact-case, forward-slash paths
  - a bare path ("bin/foo.sh") matches only that exact path -- never a substring of a longer one, so
    allowing "bin/foo.sh" does NOT allow "bin/foo.sh.orig"
  - a pattern ending in "/" ("src/") matches every path under that directory
  - globs: "*" matches any run of chars EXCEPT "/" (gitignore-style, so "src/*" covers src/a.py but
    not src/sub/b.py); "**" matches across "/" ("src/**" covers nested paths); "?" matches one
    non-"/" char; "[...]" char classes never match "/" (also when negated/ranged); "[!...]"/"[^...]"
    negates like gitignore; malformed classes (unterminated, empty, "/" or backslash inside, reversed
    range) are a usage error, never a guessed literal
  - when several rules match one path, the FIRST declared one is reported (rules keep declaration
    order; matching itself is order-independent)
  - a leading "/" is rejected: patterns are already root-anchored by definition

FAIL-CLOSED POSTURE: any git failure (nonzero exit, unresolvable base, unparseable output) reports
UNKNOWN (exit 3) -- never a "no drift" pass. A report of "ok" always means the evidence was actually
read and every changed path matched; it is never the fallback for "could not read the evidence".

Exit codes: 0 = no drift | 1 = drift found | 3 = unknown (git failure) | 2 = usage error.
"""
import fnmatch
import json
import os
import re
import subprocess
import sys

ADDITIVE = {"add", "extend", "modify"}
DESTRUCTIVE = {"replace", "remove", "rename", "migrate"}
_CLASS = {op: "additive" for op in ADDITIVE}
_CLASS.update({op: "destructive" for op in DESTRUCTIVE})


def _git(worktree, args, what):
    """Run git in the worktree. Any failure raises RuntimeError -> caller reports UNKNOWN, never ok."""
    try:
        p = subprocess.run(["git", "-C", worktree] + args, capture_output=True, text=True, timeout=120)
    except OSError as e:
        raise RuntimeError(f"could not run git for {what}: {e}")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git for {what} timed out")
    if p.returncode != 0:
        err = (p.stderr or "").strip().splitlines()
        raise RuntimeError(f"git for {what} exited {p.returncode}"
                           + (f": {err[-1]}" if err else ""))
    return p.stdout


def _charclass(pattern, i):
    """Parse '[...]' at pattern[i] -> (regex, next_index). Never matches '/'. A negated class ('[!..]'
    or '[^..]') is regex-wise '(?!/)[^..]'. An unterminated/empty/malformed class raises ValueError
    (usage error, fail closed) rather than being guessed at as a literal."""
    j = i + 1
    neg = False
    if j < len(pattern) and pattern[j] in "!^":
        neg = True
        j += 1
    items = []
    first = True
    while True:
        if j >= len(pattern):
            raise ValueError(f"unterminated character class in {pattern!r}")
        ch = pattern[j]
        if ch == "]" and not first:
            j += 1
            break
        first = False
        if ch == "/":
            raise ValueError(f"'/' inside a character class in {pattern!r}")
        if ch == "[" and pattern.startswith("[:", j):
            raise ValueError(f"POSIX class not supported in {pattern!r}")
        if ch == "\\":
            raise ValueError(f"backslash in character class in {pattern!r}")
        if j + 2 < len(pattern) and pattern[j + 1] == "-" and pattern[j + 2] != "]":
            hi = pattern[j + 2]
            if hi == "/" or hi in "[\\" or hi < ch:
                raise ValueError(f"bad range in character class in {pattern!r}")
            items.append(re.escape(ch) + "-" + re.escape(hi))
            j += 3
        else:
            items.append(re.escape(ch))
            j += 1
    if not items:
        raise ValueError(f"empty character class in {pattern!r}")
    body = "".join(items)
    return ("(?!/)[^" + body + "]" if neg else "(?!/)[" + body + "]"), j


def _translate(pattern):
    """glob pattern -> compiled regex, with gitignore-style `*`/`?` NOT crossing '/' and `**` crossing."""
    i, out = 0, "^"
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern.startswith("**/", i):
                out += "(?:.*/)?"   # gitignore a/**/b also matches a/b (zero dirs)
                i += 3
                continue
            if pattern.startswith("**", i):
                out += ".*"
                i += 2
                continue
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        elif c == "[":
            cls, nxt = _charclass(pattern, i)
            out += cls
            i = nxt
        else:
            out += re.escape(c)
            i += 1
    return re.compile(out + r"\Z")


def _compile_rules(patterns):
    """-> (list of (pattern, matcher-fn), None) or raises SystemExit(2) on a bad pattern.

    A trailing-'/' pattern is a plain directory-prefix rule (matches everything under the dir);
    anything else is a gitignore-style glob anchored at the repo root.
    """
    rules = []
    for pat in patterns:
        if not pat:
            raise SystemExit("--allow pattern must be non-empty")
        if pat.startswith("/") or pat.startswith("\\"):
            raise SystemExit(f"--allow pattern {pat!r} must be repo-relative (no leading '/')")
        if "\x00" in pat:
            raise SystemExit(f"--allow pattern {pat!r} contains a NUL byte")
        if pat.endswith("/"):
            prefix = pat[:-1] + "/"
            rules.append((pat, lambda p, _prefix=prefix: p.startswith(_prefix)))
        else:
            try:
                rx = _translate(pat)
            except (ValueError, re.error) as e:
                raise SystemExit(f"--allow pattern {pat!r} is malformed: {e}")
            rules.append((pat, lambda p, _rx=rx: _rx.match(p) is not None))
    return rules


def _matching_rule(path, rules):
    for pat, matcher in rules:
        try:
            if matcher(path):
                return pat
        except Exception as e:  # a rule that cannot be evaluated is a check failure, never a pass
            raise RuntimeError(f"allow rule {pat!r} could not be evaluated against {path!r}: {e}")
    return None


def _changed_paths(worktree, base):
    """-> dict path -> sorted set of change sources. Raises RuntimeError -> UNKNOWN on any git failure.

    Sources: "committed:<LETTER>" (diff status vs base) and "worktree:<porcelain XY>".
    """
    base_sha = _git(worktree, ["rev-parse", "--verify", f"{base}^{{commit}}"], f"resolving base {base!r}")
    head = _git(worktree, ["rev-parse", "--verify", "HEAD"], "resolving HEAD")
    paths = {}

    # committed, endpoint diff, renames split into old+new (both sides are changed paths)
    out = _git(worktree, ["diff", "--no-renames", "--name-status", "-z", base_sha.strip(), head.strip()],
               "diffing vs base")
    fields = out.split("\0")
    i = 0
    while i < len(fields):
        if not fields[i]:
            break
        status = fields[i][:1]
        i += 1
        if i >= len(fields):
            raise RuntimeError("git diff --name-status -z output ended mid-record")
        path = fields[i]
        i += 1
        if not path:
            raise RuntimeError("git diff --name-status -z produced an empty path")
        paths.setdefault(path, set()).add(f"committed:{status}")

    # working tree: staged + unstaged + untracked + uncommitted deletions. Live-verified
    # `git status --porcelain -z` record shape: "XY PATH\0" (XY is 2 fixed-position chars, ONE
    # space, then the path; NUL only TERMINATES records) -- and for renames/copies the OLD path
    # follows as the NEXT bare NUL-field, distinguishable from a fresh record only by parsing
    # sequentially after the XY that introduced it. NUL separation is what makes paths with
    # spaces/newlines/special chars unambiguous.
    out = _git(worktree, ["status", "--porcelain", "-z", "--untracked-files=all"], "reading working-tree status")
    fields = out.split("\0")
    i = 0
    while i < len(fields):
        rec = fields[i]
        i += 1
        if not rec:
            continue   # trailing NUL -> one empty field at the end
        if len(rec) < 4 or rec[2] != " ":
            raise RuntimeError(f"git status --porcelain -z produced an unparseable record: {rec!r}")
        xy = rec[:2]
        new_path = rec[3:]
        if not new_path:
            raise RuntimeError("git status --porcelain -z produced an empty path")
        if xy[:1] in ("R", "C"):
            if i >= len(fields):
                raise RuntimeError("git status rename record ended before its old path")
            old_path = fields[i]
            i += 1
            paths.setdefault(new_path, set()).add(f"worktree:{xy}")
            paths.setdefault(old_path, set()).add(f"worktree:{xy}")
        else:
            paths.setdefault(new_path, set()).add(f"worktree:{xy}")
    return paths


def report(worktree, base, patterns, as_json=False):
    rules = _compile_rules(patterns)
    try:
        paths = _changed_paths(worktree, base)
    except RuntimeError as e:
        if as_json:
            print(json.dumps({"result": "unknown", "reason": str(e)}))
        print(f"SCOPE-RESULT: unknown -- could not read the change evidence")
        print(f"UNKNOWN: {e} -- this is NOT a no-drift pass; fix the git failure and re-run")
        return 3

    drift = []
    allowed = []
    for path in sorted(paths):
        pat = _matching_rule(path, rules)
        if pat is None:
            drift.append(path)
        else:
            allowed.append((path, pat))

    if as_json:
        print(json.dumps({
            "result": "drift" if drift else "ok",
            "worktree": worktree, "base": base,
            "changed": sorted(paths), "allowed": [list(a) for a in allowed], "drift": drift,
        }))
    print(f"SCOPE: {len(paths)} changed path(s) vs base {base} "
          f"(committed diff + working tree incl. untracked/deleted)")
    for path, pat in allowed:
        print(f"OK:     {path}  (allowed by {pat!r})")
    for path in drift:
        srcs = ",".join(sorted(paths[path]))
        print(f"DRIFT:  {path}  ({srcs}; no allow rule matches)")
    if drift:
        print(f"SCOPE-RESULT: drift -- {len(drift)} changed path(s) outside the allowed list")
        return 1
    print("SCOPE-RESULT: ok -- every changed path is covered by an allowed rule")
    return 0


def _selfcheck():
    # matching semantics: deterministic, substring-proof, slash-aware
    rules = _compile_rules(["bin/foo.sh", "src/", "src/*", "src/**", "docs/??.md", "[a-c]ore.txt",
                           "pkg/**/gen_*.py"])
    cases = [
        ("bin/foo.sh", "bin/foo.sh"),
        ("bin/foo.sh.orig", None),          # exact path only -- never a substring match
        ("src/a.py", "src/"),               # trailing-slash dir rule
        ("src/sub/b.py", "src/"),             # nested: matched by the dir rule (declared first); src/* alone would not
        ("docs/ab.md", "docs/??.md"),
        ("docs/abc.md", None),
        ("core.txt", "[a-c]ore.txt"),
        ("dore.txt", None),
        ("pkg/deep/gen_x.py", "pkg/**/gen_*.py"),
        ("pkg/gen_x.py", "pkg/**/gen_*.py"),  # **/ spans zero dirs too
        ("other/x.py", None),
    ]
    for path, want in cases:
        got = _matching_rule(path, rules)
        assert got == want, f"match({path!r}) = {got!r}, want {want!r}"
    for bad in ("", "/abs/path", "x\x00y"):
        try:
            _compile_rules([bad])
        except SystemExit:
            pass
        else:
            raise AssertionError(f"pattern {bad!r} should have been rejected")
    for bad in ("[", "a[b", "[]", "[!]", "[a/b]", "[z-a]", "[a-/]", "[[:alpha:]]"):
        try:
            _compile_rules([bad])
        except SystemExit:
            pass
        else:
            raise AssertionError(f"malformed pattern {bad!r} should have been rejected")
    sl = _compile_rules(["a[!x]b", "c[0-9]d", "e[^x]f", "g[+--]h"])
    for path in ("a/b", "c/d", "e/f"):
        assert _matching_rule(path, sl) is None, f"char class must not match '/': {path}"
    assert _matching_rule("aqb", sl) and _matching_rule("c5d", sl) and _matching_rule("axb", sl) is None
    print("ok")


def main(argv):
    if argv[:1] == ["selfcheck"]:
        return _selfcheck()
    import argparse
    p = argparse.ArgumentParser(description="deterministic changed-paths-vs-allowlist scope report")
    p.add_argument("--worktree", required=True)
    p.add_argument("--base", required=True)
    p.add_argument("--allow", action="append", default=[],
                   help="repo-relative file or glob a changed path must match (repeatable); "
                        "also read from $SM_ALLOWED_PATHS (newline-separated) when the flag is absent")
    p.add_argument("--json", action="store_true", help="machine-readable result line on stdout")
    args = p.parse_args(argv)

    patterns = list(args.allow)
    if not patterns:
        env = os.environ.get("SM_ALLOWED_PATHS", "")
        patterns = [ln for ln in env.splitlines() if ln.strip()]
    if not patterns:
        print("need at least one --allow pattern (or $SM_ALLOWED_PATHS, newline-separated)", file=sys.stderr)
        return 2
    try:
        return report(args.worktree, args.base, patterns, as_json=args.json)
    except SystemExit as e:   # bad --allow pattern: usage error (2), never a match/pass
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
