#!/usr/bin/env python3
"""scope-overlap.py -- READ-ONLY report comparing this task's declared scopes with OPEN GitHub PRs'.

  scope-overlap.py --repo OWNER/REPO (--scope KIND:KEY=OP)... [--exclude-pr N] [--limit N] [--json]

The shared system is GitHub itself: each task's issue/PR body declares its scopes on lines of the form

    Secondmate-Scope: KIND:KEY=OPERATION          (same KIND:KEY=OP grammar as claim-ledger.py --scope)

This tool lists open PRs via `gh pr list` (read-only: no comments, labels, or writes) and reports every
PR whose declaration hits the SAME exact scope string with an operation in the OPPOSITE class
(additive vs destructive, identical rule to `claim-ledger.py conflicts`). It does not coordinate
across laptops, lock anything, or block anything -- it is advice for the supervisor/reviewer. Different
scope NAMES for the same code, and semantic compatibility, are NOT detectable here; that stays with review/tests.

Never silently "no conflicts": the result line is one of
  SCOPE-OVERLAP: none       -- every open PR was read, and none conflicts (PRs with NO declaration are
                               listed as UNDECLARED: a PR that declares nothing can't be compared)
  SCOPE-OVERLAP: conflicts  -- >=1 PR conflicts (exit 1, advisory)
  SCOPE-OVERLAP: unknown    -- gh missing/failed (auth, permission, network), unparseable output, or the
                               PR list may be truncated at --limit (exit 3). Never a "none".
Exit: 0 none | 1 conflicts | 3 unknown | 2 usage.
"""
import argparse
import json
import os
import re
import subprocess
import sys

ADDITIVE = {"add", "extend", "modify"}   # kept identical to claim-ledger.py (a test asserts it)
DESTRUCTIVE = {"replace", "remove", "rename", "migrate"}
_SCOPE_RE = re.compile(r"\A(?P<scope>[^=]+:[^=]+)=(?P<operation>[A-Za-z]+)\Z")
_DECL_RE = re.compile(r"^[ \t>*-]*Secondmate-Scope:[ \t]*(.+?)[ \t]*$", re.M)


def parse_scope(raw):
    m = _SCOPE_RE.match(raw.strip())
    if not m or m.group("operation") not in ADDITIVE | DESTRUCTIVE:
        return None
    return m.group("scope"), m.group("operation")


def declarations(body):
    """-> (valid [(scope, op)], invalid [raw]) from a PR body. Invalid lines are surfaced, not dropped."""
    good, bad = [], []
    for raw in _DECL_RE.findall(body or ""):
        p = parse_scope(raw)
        (good if p else bad).append(p or raw)
    return good, bad


def _class(op):
    return "additive" if op in ADDITIVE else "destructive"


def fetch_prs(repo, limit):
    mode = os.environ.get("SM_TEAM_MODE", "")
    if mode not in ("", "0", "1"):
        raise ValueError(f"invalid SM_TEAM_MODE={mode!r}; want 0 or 1 (no remote requests made)")
    try:
        p = subprocess.run(["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", str(limit),
                            "--json", "number,title,url,body"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"could not run gh: {e}")
    if p.returncode != 0:
        err = (p.stderr or "").strip().splitlines()
        raise RuntimeError(f"gh pr list exited {p.returncode}" + (f": {err[-1]}" if err else ""))
    try:
        prs = json.loads(p.stdout)
    except ValueError as e:
        raise RuntimeError(f"gh output is not JSON: {e}")
    if not isinstance(prs, list) or not all(isinstance(x, dict) and "number" in x for x in prs):
        raise RuntimeError("gh output has an unexpected shape")
    if len(prs) >= limit:
        raise RuntimeError(f"{len(prs)} PRs returned == --limit {limit}; list may be truncated (raise --limit)")
    return prs


def compare(mine, prs, exclude):
    hits, undeclared, invalid = [], [], []
    for pr in prs:
        if pr["number"] in exclude:
            continue
        good, bad = declarations(pr.get("body"))
        for raw in bad:
            invalid.append((pr, raw))
        if not good and not bad:
            undeclared.append(pr)
        for scope, op in good:
            for mscope, mop in mine:
                if scope == mscope and _class(op) != _class(mop):
                    hits.append((pr, scope, op, mop))
    return hits, undeclared, invalid


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--scope", action="append", default=[])
    ap.add_argument("--exclude-pr", action="append", type=int, default=[])
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    mine = []
    for raw in a.scope:
        p = parse_scope(raw)
        if not p:
            print(f"invalid --scope {raw!r}: must be KIND:KEY=OPERATION with a known operation", file=sys.stderr)
            return 2
        mine.append(p)
    if not mine:
        print("need at least one --scope", file=sys.stderr)
        return 2
    try:
        prs = fetch_prs(a.repo, a.limit)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    except RuntimeError as e:
        print("SCOPE-OVERLAP: unknown")
        print(f"UNKNOWN: {e} -- this is NOT a 'no conflicts' result; other PRs' scopes were not read")
        return 3
    hits, undeclared, invalid = compare(mine, prs, set(a.exclude_pr))
    if a.json:
        print(json.dumps({"result": "conflicts" if hits else "none",
                          "conflicts": [{"pr": p["number"], "url": p.get("url"), "scope": s, "their_op": o, "my_op": m}
                                        for p, s, o, m in hits],
                          "undeclared": [p["number"] for p in undeclared],
                          "invalid": [{"pr": p["number"], "line": r} for p, r in invalid]}))
    for p, s, o, m in hits:
        print(f"CONFLICT: PR #{p['number']} {p.get('url', '')} declares {s}={o} vs mine {s}={m} (opposite class)")
    for p in undeclared:
        print(f"UNDECLARED: PR #{p['number']} has no Secondmate-Scope line -- cannot be compared")
    for p, r in invalid:
        print(f"INVALID: PR #{p['number']} declaration {r!r} is not KIND:KEY=OPERATION -- ignored")
    print(f"SCOPE-OVERLAP: {'conflicts' if hits else 'none'} (read {len(prs)} open PR(s); advisory only, "
          "exact-name scopes only -- renamed/aliased scopes and semantic clashes are not detected)")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
