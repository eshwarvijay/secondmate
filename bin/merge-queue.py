#!/usr/bin/env python3
"""GitHub merge-queue helper for bin/merge-sequencer.sh (SM_MERGE_QUEUE=1, PR path only). Stdlib only.

  merge-queue.py discover --repo DIR --base BRANCH
  merge-queue.py merge --repo DIR --base BRANCH --pr N --head SHA [--timeout S] [--interval S] [--grace S]

Read-only except for ONE enqueue call: `gh pr merge N --match-head-commit SHA` (no --merge/--squash/--rebase/--auto/--admin,
so gh auto-detects the queue; no bypass, no settings change). Success is reported ONLY after GitHub shows the PR MERGED with
the expected head and base and a valid mergeCommit oid ("MERGED <oid>" on stdout, exit 0). Exit codes (match PR mode):
0 merged | 9 GitHub/API state unknown (failure, malformed output) | 10 queue check failed / entry removed / PR closed
| 11 timeout, PR left queued/open (never cancelled) | 12 refused (no queue, non-MERGE method, head/base moved, conflict,
enqueue rejected) | 2 usage."""
import argparse, json, os, re, subprocess, sys, time

SHA = re.compile(r"[0-9a-f]{40}")
REQUEST_DEADLINE = None
ENTRY_STATES = {"QUEUED", "AWAITING_CHECKS", "MERGEABLE", "UNMERGEABLE", "LOCKED"}
Q_CFG = ("query($owner:String!,$name:String!,$branch:String!){repository(owner:$owner,name:$name)"
         "{mergeQueue(branch:$branch){id configuration{mergeMethod}}}}")
Q_PR = ("query($owner:String!,$name:String!,$branch:String!,$number:Int!){repository(owner:$owner,name:$name)"
        "{mergeQueue(branch:$branch){id configuration{mergeMethod}} pullRequest(number:$number)"
        "{state headRefOid baseRefName mergeCommit{oid} mergeQueueEntry{id state}}}}")


class Exit(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


def clean(x, n=300):
    return re.sub(r"[^\x20-\x7e]", "?", str(x))[:n]


def gh(repo, *args):
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_PAGER="cat")
    timeout = 30 if REQUEST_DEADLINE is None else max(1, min(30, REQUEST_DEADLINE - time.monotonic()))
    try:
        p = subprocess.run(["gh", *args], cwd=repo, env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Exit(9, "gh request timed out; remote PR/queue state is UNKNOWN (not cancelled)")
    except OSError as e:
        raise Exit(9, "cannot run gh: %s" % clean(e))
    return p.returncode, p.stdout, p.stderr


def gh_json(repo, *args):
    rc, out, err = gh(repo, *args)
    if rc != 0:
        raise Exit(9, "gh %s failed: %s" % (" ".join(args[:2]), clean(err.strip().splitlines()[0] if err.strip() else rc)))
    try:
        return json.loads(out)
    except ValueError:
        raise Exit(9, "gh %s returned non-JSON output" % " ".join(args[:2]))


def resolve_repo(repo):
    d = gh_json(repo, "repo", "view", "--json", "nameWithOwner")
    nwo = d.get("nameWithOwner") if isinstance(d, dict) else None
    if not isinstance(nwo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", nwo):
        raise Exit(9, "could not resolve the GitHub repository (nameWithOwner)")
    return nwo.split("/", 1)


def graphql(repo, query, owner, name, base, number=None):
    args = ["api", "graphql", "-f", "query=" + query, "-f", "owner=" + owner, "-f", "name=" + name, "-f", "branch=" + base]
    if number is not None:
        args += ["-F", "number=%d" % number]
    d = gh_json(repo, *args)
    try:
        if d.get("errors"):
            raise Exit(9, "GraphQL errors: " + clean(json.dumps(d["errors"])[:200]))
        r = d["data"]["repository"]
        if not isinstance(r, dict):
            raise TypeError
    except (AttributeError, KeyError, TypeError):
        raise Exit(9, "malformed GraphQL response")
    return r


def check_queue(repo_data, base):
    if "mergeQueue" not in repo_data:
        raise Exit(9, "merge queue configuration missing from response (UNKNOWN)")
    q = repo_data["mergeQueue"]
    if q is None:
        raise Exit(12, "REFUSE: no GitHub merge queue is configured for branch '%s'. Not bypassed; configure it by hand." % clean(base))
    try:
        method = q["configuration"]["mergeMethod"]
        qid = q["id"]
    except (KeyError, TypeError):
        raise Exit(9, "merge queue configuration unreadable (unknown infrastructure) -- failing closed")
    if not isinstance(qid, str) or not qid or not isinstance(method, str):
        raise Exit(9, "merge queue configuration malformed -- failing closed")
    if method != "MERGE":
        raise Exit(12, "REFUSE: merge queue for '%s' uses mergeMethod=%s; only MERGE keeps the reviewed sha an ancestor of the base." % (clean(base), clean(method, 40)))
    return qid


def read_pr(p):
    """-> (state, head, base, merge_oid|None, entry_state|None); raises Exit(9) on malformed."""
    try:
        if not isinstance(p, dict):
            raise TypeError
        state, head, base = p["state"], p["headRefOid"], p["baseRefName"]
        mc = p["mergeCommit"]
        if mc is not None and (not isinstance(mc, dict) or not isinstance(mc.get("oid"), str)):
            raise TypeError
        oid = mc["oid"] if mc is not None else None
        e = p["mergeQueueEntry"]
        if e is not None:
            if (not isinstance(e, dict) or not isinstance(e.get("id"), str) or not e["id"]
                    or not isinstance(e.get("state"), str) or e["state"] not in ENTRY_STATES):
                raise TypeError
        es = e["state"] if e is not None else None
        if not all(isinstance(x, str) for x in (state, head, base)):
            raise TypeError
    except (KeyError, TypeError, AttributeError):
        raise Exit(9, "PR not found or malformed PR data in GraphQL response")
    return state, head, base, oid, es


def cmd_discover(a):
    owner, name = resolve_repo(a.repo)
    check_queue(graphql(a.repo, Q_CFG, owner, name, a.base), a.base)
    print("QUEUE OK")


def cmd_merge(a):
    global REQUEST_DEADLINE
    if not SHA.fullmatch(a.head):
        raise Exit(2, "--head must be a full 40-hex sha")
    deadline = time.monotonic() + a.timeout
    REQUEST_DEADLINE = deadline
    owner, name = resolve_repo(a.repo)
    enqueued = False
    errs = misses = 0
    miss_since = None
    seen_entry = False
    diag = "no observation yet"
    unknown_diag = False
    first = True
    while True:
        try:
            r = graphql(a.repo, Q_PR, owner, name, a.base, a.pr)
            check_queue(r, a.base)  # Revalidate policy while waiting, not just before enqueue.
            state, head, base, oid, es = read_pr(r.get("pullRequest"))
            errs = 0
        except Exit as e:
            if e.code != 9 or first:
                raise
            errs += 1
            diag, unknown_diag = "API unknown: " + e.msg, True
            if errs >= 3:
                raise Exit(9, "%s (3 consecutive failures; PR #%d state unknown)" % (e.msg, a.pr))
            state = None
        if state is not None:
            if head != a.head:
                raise Exit(12, "REFUSE: PR #%d head is %s, expected %s -- not merging / not trusting." % (a.pr, clean(head[:12]), a.head[:12]))
            if base != a.base:
                raise Exit(12, "REFUSE: PR #%d base is '%s', expected '%s'." % (a.pr, clean(base), clean(a.base)))
            if state == "MERGED":
                if oid and SHA.fullmatch(oid):
                    print("MERGED " + oid)
                    return
                diag, unknown_diag = "MERGED but mergeCommit oid not yet valid", True
            elif state == "CLOSED":
                raise Exit(10, "PR #%d was closed without merging (removed from the queue / closed)." % a.pr)
            elif state != "OPEN":
                raise Exit(9, "PR #%d has unknown state '%s'" % (a.pr, clean(state, 40)))
            else:
                unknown_diag = False
                if es is not None:
                    if es == "UNMERGEABLE":
                        raise Exit(10, "PR #%d queue entry is UNMERGEABLE; inspect its checks/reviews. Resources retained." % a.pr)
                    seen_entry, misses, miss_since = True, 0, None
                    diag = "queued (entry state %s)" % clean(es, 40)
                else:
                    if not enqueued and first:
                        rc, out, err = gh(a.repo, "pr", "view", str(a.pr), "--json", "mergeStateStatus")
                        try:
                            mss = json.loads(out)["mergeStateStatus"] if rc == 0 else None
                        except (ValueError, KeyError, TypeError):
                            mss = None
                        if mss is None:
                            raise Exit(9, "could not read mergeStateStatus of PR #%d" % a.pr)
                        if mss == "DIRTY":
                            raise Exit(12, "REFUSE: PR #%d has textual conflicts with '%s' (mergeStateStatus=DIRTY). PR left open." % (a.pr, clean(a.base)))
                        rc, out, err = gh(a.repo, "pr", "merge", str(a.pr), "--match-head-commit", a.head)
                        if rc != 0:
                            raise Exit(12, "REFUSE: enqueue of PR #%d rejected by GitHub (no override, no bypass): %s" % (a.pr, clean(" ".join((err or out).split()), 400)))
                        enqueued = True
                        print("NOTE: PR #%d submitted to the merge queue (enqueue exit 0 is not merged)." % a.pr, file=sys.stderr)
                        diag = "enqueue accepted, entry not visible yet"
                    else:
                        diag = "no queue entry"
                    misses += 1
                    miss_since = miss_since or time.monotonic()
                    if (enqueued or not first) and misses >= 2 and time.monotonic() - miss_since >= a.grace:
                        raise Exit(10, "PR #%d is open but has no merge-queue entry after %ds grace (%s): removed/ejected from the queue or never entered. Nothing merged." % (
                            a.pr, a.grace, "was queued before" if seen_entry else "never observed queued"))
        first = False
        if time.monotonic() >= deadline:
            if unknown_diag:
                raise Exit(9, "timeout with PR #%d state unknown: %s" % (a.pr, diag))
            raise Exit(11, "TIMEOUT: PR #%d still pending after %ds (%s). It stays queued/open; not cancelled." % (a.pr, a.timeout, diag))
        time.sleep(max(0.0, min(a.interval, deadline - time.monotonic())))


def main(argv):
    ap = argparse.ArgumentParser(prog="merge-queue.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for n in ("discover", "merge"):
        s = sub.add_parser(n)
        s.add_argument("--repo", required=True)
        s.add_argument("--base", required=True)
        if n == "merge":
            s.add_argument("--pr", type=int, required=True)
            s.add_argument("--head", required=True)
            s.add_argument("--timeout", type=int, default=1800)
            s.add_argument("--interval", type=int, default=20)
            s.add_argument("--grace", type=int, default=os.environ.get("SM_QUEUE_GRACE", "60"))
    a = ap.parse_args(argv)
    if os.environ.get("SM_TEAM_MODE", "") not in ("", "0", "1"):
        ap.error("invalid SM_TEAM_MODE: want 0 or 1 (no remote requests made)")
    if a.cmd == "merge" and (a.pr <= 0 or min(a.timeout, a.interval, a.grace) < 0):
        ap.error("--pr must be positive; timeout, interval and grace must be nonnegative")
    try:
        {"discover": cmd_discover, "merge": cmd_merge}[a.cmd](a)
    except Exit as e:
        print(e.msg, file=sys.stderr)
        return e.code
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
