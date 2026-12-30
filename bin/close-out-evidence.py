#!/usr/bin/env python3
"""close-out-evidence.py -- fail-closed TEAM-mode engine behind bin/close-out.sh (SM_TEAM_MODE=1).

Phase 1 gathers evidence with read-only queries (argv only, never a shell, never interpolated code).
Every query that errors is UNKNOWN (exit 3), never "clean"/"absent". Any known violation is REFUSE
(exit 1). Nothing is removed until ALL applicable preconditions are known and satisfied.
Phase 2 acts in order: worktree removal -> `git branch -d` -> token-auth claim release. A failed step
stops the chain (later resources kept) and exits 4 (PARTIAL). Exit 0 only when every step succeeded.
No --force, no reset, no discard anywhere.
"""
import argparse, hmac, json, os, re, stat, subprocess, sys

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
TASK_RE = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")
unknown, refuse = [], []
ENV = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C", PYTHONDONTWRITEBYTECODE="1")
for _git_var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
    ENV.pop(_git_var, None)


def run(argv, cwd=None):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, cwd=cwd, env=ENV, timeout=120)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return 127, "", str(e)


def git(repo, *a):
    return run(["git", "-C", repo, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *a])


def real(p):
    return os.path.realpath(p)


def finish_pre():
    if unknown:
        print("UNKNOWN (nothing was changed):", file=sys.stderr)
        for m in unknown + refuse:
            print(f"  - {m}", file=sys.stderr)
        sys.exit(3)
    if refuse:
        print("REFUSE (nothing was changed):", file=sys.stderr)
        for m in refuse:
            print(f"  - {m}", file=sys.stderr)
        sys.exit(1)


def branch_state(repo, branch):
    rc, _, err = git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
    if rc == 0:
        return True
    if rc == 1:
        return False
    unknown.append(f"git show-ref {branch} errored (rc={rc}): {err.strip()}")
    return None


def registry(repo):
    """Parse `git worktree list --porcelain -z` -> list of dicts, or None on error."""
    rc, out, err = git(repo, "worktree", "list", "--porcelain", "-z")
    if rc != 0:
        unknown.append(f"git worktree list errored (rc={rc}): {err.strip()}")
        return None
    ents, cur = [], None
    for f in out.split("\0"):
        if f == "":
            if cur:
                ents.append(cur); cur = None
            continue
        k, _, v = f.partition(" ")
        if k == "worktree":
            cur = {"path": v}
        elif cur is not None:
            cur[k] = v
    if cur:
        ents.append(cur)
    return ents


def herdr_json(*a):
    rc, out, err = run(["herdr", *a])
    if rc != 0:
        unknown.append(f"herdr {' '.join(a)} failed (rc={rc}): {err.strip()[:200]}")
        return None
    try:
        o = json.loads(out)
        if not isinstance(o, dict) or "error" in o or not isinstance(o.get("result"), dict):
            raise ValueError("not a success envelope")
        return o["result"]
    except ValueError as e:
        unknown.append(f"herdr {' '.join(a)}: malformed/error response ({e})")
        return None


def inside(path, root):
    try:
        return os.path.commonpath([real(path), root]) == root
    except ValueError:
        return False


def herdr_owner(wt):
    """Exact workspace owning checkout `wt` via structured queries; returns (known, workspace_id|None)."""
    n = len(unknown)
    ws = herdr_json("workspace", "list")
    panes = herdr_json("pane", "list")
    if ws is not None and not (isinstance(ws.get("workspaces"), list) and all(
            isinstance(w, dict) and isinstance(w.get("workspace_id"), str) and w["workspace_id"].strip()
            for w in ws["workspaces"])):
        unknown.append("herdr workspace list: schema invalid"); ws = None
    if panes is not None and not (isinstance(panes.get("panes"), list) and all(
            isinstance(p, dict) and isinstance(p.get("workspace_id"), str) and p["workspace_id"].strip()
            for p in panes["panes"])):
        unknown.append("herdr pane list: schema invalid"); panes = None
    if ws is None or panes is None or len(unknown) > n:
        return False, None
    owners = []
    for w in ws["workspaces"]:
        if "worktree" not in w or w["worktree"] is None:
            continue  # explicit clean nonownership: a plain (non-worktree) workspace
        wtinfo = w["worktree"]
        if not isinstance(wtinfo, dict):
            unknown.append(f"herdr workspace {w['workspace_id']}: malformed worktree field"); return False, None
        cp = wtinfo.get("checkout_path")
        if not isinstance(cp, str) or not cp or not os.path.isabs(cp):
            unknown.append(f"herdr workspace {w['workspace_id']}: worktree.checkout_path missing/malformed"); return False, None
        if real(cp) == wt:
            owners.append(w["workspace_id"])
    if len(owners) > 1:
        unknown.append(f"herdr: {len(owners)} workspaces claim {wt}"); return False, None
    owner = owners[0] if owners else None
    for p in panes["panes"]:
        cwd = p.get("cwd")
        # cwd must be a nonempty ABSOLUTE path: a relative one would be resolved against THIS process's
        # CWD and could be misread as clean nonownership. Malformed => UNKNOWN, never a fallback.
        if not isinstance(cwd, str) or not cwd or not os.path.isabs(cwd):
            unknown.append(f"herdr pane {p.get('pane_id', '?')}: cwd missing/not an absolute path"); return False, None
        # foreground_cwd: null (no foreground process) or a nonempty absolute string. The Herdr schema is
        # not known to use "" for "none" (null is the documented absent form), so "" is refused as malformed.
        fg = p.get("foreground_cwd")
        if fg is not None and (not isinstance(fg, str) or not fg or not os.path.isabs(fg)):
            unknown.append(f"herdr pane {p.get('pane_id', '?')}: foreground_cwd must be null or a nonempty absolute path"); return False, None
        for c in (cwd, fg):
            if c and inside(c, wt) and p["workspace_id"] != owner:
                refuse.append(f"herdr pane {p.get('pane_id', '?')} (workspace {p['workspace_id']}) is inside {wt} but not owned by its workspace")
                break
    return True, owner


def claim_cli(repo, *a):
    return run([sys.executable, os.path.join(HERE, "claim-ledger.py"), *a], cwd=repo)


def main():
    # Validate team & memory modes FIRST: invalid => exit 2 before any git/herdr/claim invocation.
    mode = os.environ.get("SM_TEAM_MODE", "")
    if mode not in ("", "0", "1"):
        print(f"invalid SM_TEAM_MODE={mode!r}; want 0 or 1", file=sys.stderr); sys.exit(2)
    funes_mem = os.environ.get("SM_FUNES_MEMORY", "")
    if funes_mem not in ("", "0", "1"):
        print(f"invalid SM_FUNES_MEMORY={funes_mem!r}; want 0 or 1", file=sys.stderr); sys.exit(2)
    ap = argparse.ArgumentParser()
    for n in ("repo", "task-id", "owner", "token", "branch", "base", "worktree", "backend"):
        ap.add_argument("--" + n)
    a = ap.parse_args()
    if a.backend not in ("git", "herdr"):
        sys.exit("TEAM mode requires --backend git|herdr")
    if not TASK_RE.match(a.task_id or ""):
        sys.exit("invalid --task-id (must match [A-Za-z0-9_-]{1,128})")
    branch = a.branch or f"sm/{a.task_id}"
    if git(a.repo, "check-ref-format", "--branch", branch)[0] != 0 or branch.startswith("-"):
        sys.exit(f"invalid --branch {branch!r}")
    base = a.base or "origin/main"
    remote, _, rbranch = base.partition("/")
    if not remote or not rbranch:
        sys.exit("TEAM mode --base must be <remote>/<branch>")

    # ---- phase 1: evidence (read-only apart from refreshing the remote-tracking base) ----
    rc, top, err = git(a.repo, "rev-parse", "--show-toplevel")
    rc2, gd, _ = git(a.repo, "rev-parse", "--absolute-git-dir")
    rc3, cd, _ = git(a.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if rc or rc2 or rc3:
        print(f"UNKNOWN: cannot resolve repo {a.repo}: {err.strip()}", file=sys.stderr); sys.exit(3)
    top, gd, cd = real(top.strip()), real(gd.strip()), real(cd.strip())
    if gd != cd:
        print("REFUSE: --repo must be the primary checkout, not a linked worktree", file=sys.stderr); sys.exit(1)

    baseref = f"refs/remotes/{remote}/{rbranch}"
    rc, _, err = git(a.repo, "fetch", "-q", "--no-tags", remote, f"+refs/heads/{rbranch}:{baseref}")
    if rc != 0:
        unknown.append(f"fresh fetch of {base} failed (rc={rc}); refusing to trust stale refs: {err.strip()[:200]}")
    elif git(a.repo, "rev-parse", "--verify", "--quiet", baseref + "^{commit}")[0] != 0:
        unknown.append(f"fetched base {baseref} does not resolve")

    exists = branch_state(a.repo, branch)
    ents = registry(a.repo)
    wt = None
    if ents is not None and exists is not None:
        mine = [e for e in ents if e.get("branch") == f"refs/heads/{branch}"]
        given = real(a.worktree) if a.worktree else None
        bad_given = False
        if given is not None:
            hit = [e for e in ents if real(e["path"]) == given]
            if not hit:
                refuse.append(f"--worktree {a.worktree} is not a registered worktree of {top}"); bad_given = True
            elif hit[0].get("branch") != f"refs/heads/{branch}":
                refuse.append(f"--worktree {a.worktree} is registered for {hit[0].get('branch', 'detached HEAD')}, not {branch}"); bad_given = True
        if len(mine) > 1:
            refuse.append(f"branch {branch} checked out in {len(mine)} worktrees: refusing ambiguity")
        if exists is False and (mine or (given and not bad_given)):
            refuse.append(f"branch {branch} absent but a registered worktree persists; resolve manually")
        elif len(mine) == 1 and not bad_given:
            e = mine[0]
            wt = real(e["path"])
            if wt == top or e is ents[0]:
                refuse.append(f"worktree {wt} is the primary checkout")
            elif "locked" in e:
                refuse.append(f"worktree {wt} is locked")
            elif "prunable" in e or not os.path.isdir(wt):
                refuse.append(f"worktree {wt} is registered but missing/prunable; resolve manually")
            else:
                rcc, cdw, _ = git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")
                rcg, gdw, _ = git(wt, "rev-parse", "--absolute-git-dir")
                rcs, st, es = git(wt, "status", "--porcelain=v1", "--untracked-files=all", "-z")
                if rcc or rcg or real(cdw.strip()) != cd:
                    unknown.append(f"cannot prove {wt} belongs to {top}")
                elif rcs != 0:
                    unknown.append(f"git status in {wt} errored (rc={rcs}): {es.strip()[:200]}")
                else:
                    if st:
                        refuse.append(f"worktree {wt} is dirty")
                    g = real(gdw.strip())
                    busy = [n for n in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
                                        "rebase-merge", "rebase-apply", "sequencer") if os.path.exists(os.path.join(g, n))]
                    if busy:
                        refuse.append(f"worktree {wt} has an unfinished git operation: {', '.join(busy)}")
    if exists and not unknown:
        rc, _, err = git(a.repo, "merge-base", "--is-ancestor", f"refs/heads/{branch}", baseref)
        if rc == 1:
            refuse.append(f"branch {branch} is not an ancestor of freshly fetched {base}")
        elif rc != 0:
            unknown.append(f"git merge-base --is-ancestor errored (rc={rc}): {err.strip()[:200]}")

    # claim: absence is only believed after a successful, clean status query
    claim_open = None
    rc, out, err = claim_cli(a.repo, "status", "--json")
    rows = None
    if rc != 0:
        unknown.append(f"claim status query failed or ledger unreadable/invalid (rc={rc}): {(err or out).strip()[:200]}")
    else:
        try:
            o = json.loads(out)
            rows = o["claims"]
            if not isinstance(rows, list) or not all(
                    isinstance(r, dict) and isinstance(r.get("task_id"), str) and isinstance(r.get("owner"), str)
                    for r in rows):
                raise ValueError("bad claims shape")
        except (ValueError, KeyError, TypeError):
            rows = None
            unknown.append("claim status --json output unparseable")
    if rows is not None:
        row = [r for r in rows if r["task_id"] == a.task_id]
        if len(row) > 1:
            unknown.append(f"claim status lists {len(row)} open claims for {a.task_id}")
        else:
            claim_open = bool(row)
            if row and row[0]["owner"] != a.owner:  # full exact owner, never a substring/prefix
                refuse.append(f"claim {a.task_id} is owned by {row[0]['owner']!r}, not --owner {a.owner!r}")
            elif row:
                rc, tok, err = claim_cli(a.repo, "token", "--task-id", a.task_id)
                if rc != 0:
                    unknown.append(f"claim token query failed: {err.strip()[:200]}")
                elif not hmac.compare_digest(tok.strip().encode(), (a.token or "").encode()):
                    refuse.append(f"claim {a.task_id}: supplied token does not match (not treated as absent)")

    ws_id = None
    if wt and a.backend == "herdr" and not unknown:
        known, ws_id = herdr_owner(wt)
    finish_pre()

    # ---- phase 2: act; any failure stops the chain and keeps the remaining resources ----
    def partial(msg, kept):
        print(f"PARTIAL FAILURE: {msg}; kept: {', '.join(kept)}", file=sys.stderr); sys.exit(4)

    if wt:
        # Harvest optional maker deferred out-of-scope observations (<wt>/.secondmate/deferred.md)
        # into <git-common-dir>/secondmate-deferred/<task_id>.md before worktree removal.
        try:
            sec_dir = os.path.join(wt, ".secondmate")
            def_src = os.path.join(sec_dir, "deferred.md")
            if not os.path.islink(wt) and os.path.lexists(sec_dir) and not os.path.islink(sec_dir) and os.path.lexists(def_src):
                lst = os.lstat(def_src)
                if stat.S_ISREG(lst.st_mode) and not stat.S_ISLNK(lst.st_mode):
                    fd = os.open(def_src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                    try:
                        fst = os.fstat(fd)
                        if stat.S_ISREG(fst.st_mode) and (fst.st_dev, fst.st_ino) == (lst.st_dev, lst.st_ino):
                            chunks = []
                            tot = 0
                            while tot <= 65536:
                                buf = os.read(fd, 65537 - tot)
                                if not buf:
                                    break
                                chunks.append(buf)
                                tot += len(buf)
                            raw_def = b"".join(chunks)
                        else:
                            raw_def = b""
                    finally:
                        os.close(fd)
                    if 0 < len(raw_def) <= 65536 and b"\x00" not in raw_def:
                        crc, cout, _ = git(a.repo, "rev-parse", "--git-common-dir")
                        if crc == 0 and cout.strip():
                            cdir = cout.strip()
                            if not os.path.isabs(cdir):
                                cdir = os.path.join(top, cdir)
                            ddir = os.path.join(real(cdir), "secondmate-deferred")
                            if not os.path.islink(ddir):
                                os.makedirs(ddir, mode=0o700, exist_ok=True)
                                dst = os.path.join(ddir, f"{a.task_id}.md")
                                if not os.path.islink(dst):
                                    tmp = os.path.join(ddir, f".tmp-{os.getpid()}-{a.task_id}.md")
                                    wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
                                    try:
                                        os.write(wfd, raw_def)
                                    finally:
                                        os.close(wfd)
                                    os.replace(tmp, dst)
        except OSError as exc:
            print(f"WARNING: deferred observations harvest failed for {wt} ({exc}); continuing teardown", file=sys.stderr)
        if funes_mem != "0":
            prc, _, perr = run([
                sys.executable, "-B",
                os.path.join(HERE, "preserve-worktree-traces.py"),
                "--repo", top, "--worktree", wt,
            ])
            if prc != 0:
                detail = perr.strip()[:200] or f"rc={prc}"
                print(
                    f"WARNING: preserve-worktree-traces failed for {wt} ({detail}); continuing teardown",
                    file=sys.stderr,
                )
        if ws_id:
            rc, out, err = run(["herdr", "worktree", "remove", "--workspace", ws_id])
            try:
                o = json.loads(out) if out.strip() else {}
                bad = not isinstance(o, dict) or "error" in o
            except ValueError:
                bad = False
            if rc != 0 or bad:
                partial(f"herdr worktree remove failed (rc={rc}) {err.strip()[:200]}", ["branch", "claim"])
            print(f"worktree {wt}: removed via herdr workspace {ws_id}")
        else:
            rc, _, err = git(a.repo, "worktree", "remove", wt)
            if rc != 0:
                partial(f"git worktree remove {wt} failed: {err.strip()[:200]}", ["worktree", "branch", "claim"])
            print(f"worktree {wt}: removed")
        ents = registry(a.repo)
        if ents is None or os.path.exists(wt) or any(real(e["path"]) == wt for e in ents):
            partial(f"worktree {wt} still present/unverifiable after removal: {'; '.join(unknown)}", ["branch", "claim"])
        exists = branch_state(a.repo, branch)
        if exists is None:
            partial("branch state unknown after worktree removal", ["branch", "claim"])
    else:
        print("worktree: none registered")
    if exists:
        rc, _, err = git(a.repo, "branch", "-d", branch)
        if rc != 0:
            partial(f"git branch -d {branch} failed: {err.strip()[:200]}", ["branch", "claim"])
        if branch_state(a.repo, branch) is not False:
            partial(f"branch {branch} still present after deletion", ["branch", "claim"])
        print(f"branch {branch} deleted")
    else:
        print(f"branch {branch}: not present")
    if claim_open:
        rc, _, err = claim_cli(a.repo, "release", "--task-id", a.task_id, "--owner", a.owner, "--token", a.token)
        if rc != 0:
            partial(f"claim release failed: {err.strip()[:200]}", ["claim"])
        print(f"claim {a.task_id} released")
    else:
        print(f"claim {a.task_id}: not open (status query succeeded)")
    if funes_mem != "0" and os.environ.get("SM_FUNES_AUTO_SYNC", "").strip() != "0":
        auto_py = os.path.join(HERE, "auto-sync-memory.py")
        if os.path.isfile(auto_py):
            run([sys.executable, "-B", "-S", auto_py, "--trigger", "close-out", "--repo", top])
    print(f"close-out complete: {a.task_id} (branch {branch}, base {base})")


if __name__ == "__main__":
    main()
