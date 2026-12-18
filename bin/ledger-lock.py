#!/usr/bin/env python3
"""ledger-lock.py -- the single place for secondmate's ledger append-locking and ledger-only-dirt logic.

  ledger-lock.py append --path P                 one record line on stdin -> locked, whole-line O_APPEND write
  ledger-lock.py dirt --repo R [--exclude REL]...   classify `git status`; exit 0 iff NO refusing ("OTHER") entry
  ledger-lock.py commit --repo R --message M [--exclude REL]...
                                                 commit ONLY verified ledger-only dirt, by explicit path
  ledger-lock.py retry-count --repo R --task T   prior "audit: ledgers right before T merge" commits (last 500)
  ledger-lock.py tolerated                       paths on stdin (one per line): exit 0 iff EVERY one is a committable
                                                 tolerated ledger path (empty input = 0); used by merge-sequencer --via-pr
  ledger-lock.py verify-new-delta --repo R --base B --head H
                                                 Git-object proof of new immutable bookkeeping additions
  ledger-lock.py selfcheck                       (also --selfcheck)

Lock convention: writers take an exclusive flock on "<ledger>.lock" (audit/INDEX.md, audit/flow|decision|
reviews/* share "audit/INDEX.md.lock"). Acquisition is a bounded poll (SM_LEDGER_LOCK_TIMEOUT seconds,
default 30) -- never blocks forever. `commit` takes the same locks, so it can never see (or commit) a torn
line. Nothing here ever stashes, resets, checks out or rewrites ledger content.

Exit codes: verify-new-delta 0 allowed, 1 refused, 3 unknown | append 0/1/2 (2 = team refused) | dirt 0 ledger-only-or-clean, 1 has OTHER entries | commit 0 done-or-nothing,
1 refused (OTHER entries present, nothing touched), 3 lock/git failure | retry-count 0.
"""
import json, os, re, stat, subprocess, sys, tempfile, time

JSONL = ("audit/lens-coverage.jsonl", "audit/merge-ledger.jsonl", "audit/metrics.jsonl", "decisions.jsonl")
INDEX = "audit/INDEX.md"
INDEX_LOCK = INDEX + ".lock"
EVENTS_PREFIX = "audit/events/"  # team-mode (SM_TEAM_MODE=1) event store: audit/events/<kind>/<unique-id>.json
NEW_ONLY = (("audit/flow/", ".md"), ("audit/decision/", ".md"), ("audit/reviews/", ".json"))
NAME = re.compile(r"^[A-Za-z0-9._-]+$")
ALLOWED_XY = {" M", "M ", "MM", "A ", "AM", "??"}
SUBJECT = "audit: ledgers right before {} merge"


def _team_mode():
    value = os.environ.get("SM_TEAM_MODE", "")
    if value not in ("", "0", "1"):
        raise ValueError(f"invalid SM_TEAM_MODE={value!r}; want 0 or 1")
    return value == "1"


def lock_timeout():
    try:
        return float(os.environ.get("SM_LEDGER_LOCK_TIMEOUT", "30"))
    except ValueError:
        return 30.0


def acquire(lock_path, timeout=None):
    """Exclusive flock on lock_path, polling LOCK_NB until the deadline. Returns the open fd."""
    import fcntl
    timeout = lock_timeout() if timeout is None else timeout
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise TimeoutError(f"could not lock {lock_path} within {timeout:g}s (SM_LEDGER_LOCK_TIMEOUT)")
            time.sleep(0.02)


def release(fd):
    os.close(fd)  # closing drops the flock


def write_all(fd, data):
    while data:
        n = os.write(fd, data)
        data = data[n:]


def append_line(path, line):
    if "\n" in line or "\r" in line:
        raise ValueError("record must be a single line")
    fd = acquire(path + ".lock")
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        out = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            write_all(out, (line + "\n").encode("utf-8"))
        finally:
            os.close(out)
    finally:
        release(fd)


def atomic_write(path, text):
    """Write text to path via a same-directory temp file + os.replace (readers never see a partial file)."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", newline="") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- classification
def git(repo, *args, env=None):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, env=env)


def lock_for(rel):
    return rel + ".lock" if rel in JSONL else INDEX_LOCK


def _valid_json_lines(data):
    if data and not data.endswith(b"\n"):
        return False
    try:
        for ln in data.split(b"\n")[:-1]:
            json.loads(ln.decode("utf-8"))
    except ValueError:
        return False
    return True


def _regular(top, path_from_top):
    """lstat every component below the toplevel: no symlink anywhere, final entry a regular file."""
    cur = top
    parts = path_from_top.split("/")
    try:
        for i, p in enumerate(parts):
            cur = os.path.join(cur, p)
            m = os.lstat(cur).st_mode
            if stat.S_ISLNK(m):
                return False
            if i < len(parts) - 1 and not stat.S_ISDIR(m):
                return False
        return stat.S_ISREG(m)
    except OSError:
        return False


def _tolerated(rel):
    """-> 'jsonl' | 'index' | 'new' | 'lock' | None for an R-relative path (exact case)."""
    if rel in JSONL:
        return None if _team_mode() else "jsonl"
    if rel == INDEX:
        return None if _team_mode() else "index"
    if rel == INDEX_LOCK or rel in tuple(j + ".lock" for j in JSONL):
        return "lock"
    if rel.startswith(EVENTS_PREFIX):
        # Same grammar as downstream attestation: never classify a path lookalike as an event.
        return "new" if re.fullmatch(
            r"audit/events/[a-z0-9][a-z0-9-]{0,31}/[A-Za-z0-9][A-Za-z0-9_-]*\.json", rel) else None
    for pre, suf in NEW_ONLY:
        if rel.startswith(pre) and rel.endswith(suf):
            name = rel[len(pre):-len(suf)]
            if name and NAME.match(name) and ".." not in name:
                return "new"
    return None


def classify(repo, excludes=()):
    """-> (ledgers, others): ledgers = [(rel, kind)] tolerated, others = ["XY path"] refusing."""
    top = git(repo, "rev-parse", "--show-toplevel").stdout.decode().strip()
    prefix = git(repo, "rev-parse", "--show-prefix").stdout.decode().strip()
    if not top:
        return [], ["?? <not a git working tree>"]
    ex = [prefix + e.strip("/") for e in excludes if e.strip("/") not in ("", ".")]  # caller's R-relative -> toplevel-relative
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    # REPOSITORY-WIDE (no pathspec): mixed dirt anywhere, inside or outside a subdirectory R, must refuse.
    st = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", env=env)
    if st.returncode != 0:
        return [], ["?? <git status failed>"]
    toks = st.stdout.decode("utf-8", "surrogateescape").split("\0")
    ledgers, others, i = [], [], 0
    while i < len(toks):
        t = toks[i]; i += 1
        if len(t) < 4:
            continue
        xy, full = t[:2], t[3:]
        if "R" in xy or "C" in xy:
            i += 1  # skip the rename/copy source path
        if any(full == e or full.startswith(e + "/") for e in ex):
            continue
        # only prefix+<tolerated path> can be a LEDGER; anything outside R is OTHER
        kind = _tolerated(full[len(prefix):]) if xy in ALLOWED_XY and full.startswith(prefix) else None
        if kind and _entry_ok(repo, top, prefix, full[len(prefix):], xy, kind):
            ledgers.append((full[len(prefix):], kind))
        else:
            others.append(f"{xy} {full}")
    return ledgers, others


def _event_blob_ok(rel, data):
    try:
        record = json.loads(data.decode("utf-8"))
        kind, filename = rel[len(EVENTS_PREFIX):].split("/")
        return (data.count(b"\n") == 1 and data.endswith(b"\n")
                and isinstance(record, dict) and record.get("event_kind") == kind
                and record.get("event_id") == filename[:-5])
    except (ValueError, UnicodeError):
        return False


def _entry_ok(repo, top, prefix, rel, xy, kind):
    if not _regular(top, prefix + rel):
        return False
    if kind == "lock":
        return xy == "??"
    if kind == "new":
        if xy not in ("??", "A ", "AM"):
            return False
        if rel.startswith(EVENTS_PREFIX):  # team-mode event: one valid JSON line, or it is not committable
            try:
                with open(os.path.join(top, prefix + rel), "rb") as f:
                    data = f.read()
            except OSError:
                return False
            return not (os.stat(os.path.join(top, prefix + rel)).st_mode & 0o111) and _event_blob_ok(rel, data)
        return True
    if kind == "index":
        return True  # regenerated in place
    try:
        with open(os.path.join(top, prefix + rel), "rb") as f:
            work = f.read()
    except OSError:
        return False
    if xy in (" M", "M ", "MM"):  # tracked ledger: must be a PURE APPEND onto HEAD's bytes
        p = git(repo, "show", "HEAD:./" + rel)
        if p.returncode != 0:
            return False
        head = p.stdout
        if head and not head.endswith(b"\n"):
            return False
        return work.startswith(head) and _valid_json_lines(work[len(head):])
    return _valid_json_lines(work)  # untracked / newly added: every line valid JSON


# ---------------------------------------------------------------- commands
def cmd_dirt(a):
    ledgers, others = classify(a.repo, a.exclude)
    for rel, _ in ledgers:
        print("LEDGER " + rel)
    for o in others:
        print("OTHER " + o)
    return 1 if others else 0


def cmd_commit(a):
    ledgers, others = classify(a.repo, a.exclude)
    if others:
        for o in others:
            print("OTHER " + o)
        return 1
    held = {}
    try:
        for _ in range(5):
            need = sorted({lock_for(r) for r, k in ledgers if k != "lock"} - set(held))
            for lp in need:  # sorted, bounded-poll acquisition
                held[lp] = acquire(os.path.join(os.path.abspath(a.repo), lp))
            ledgers, others = classify(a.repo, a.exclude)  # re-verify UNDER the locks
            if others:
                for o in others:
                    print("OTHER " + o)
                return 1
            if {lock_for(r) for r, k in ledgers if k != "lock"} <= set(held):
                break
        else:
            print("ledger-lock: ledger set kept changing while locking", file=sys.stderr)
            return 3
        paths = sorted(r for r, k in ledgers if k != "lock")
        if not paths:
            return 0
        for attempt in range(3):
            r = git(a.repo, "add", "--", *paths)
            if r.returncode == 0:
                r = git(a.repo, "commit", "-q", "-m", a.message, "--", *paths)
            if r.returncode == 0:
                print(git(a.repo, "rev-parse", "HEAD").stdout.decode().strip())
                return 0
            err = (r.stderr + r.stdout).decode("utf-8", "replace")
            if "index.lock" in err and attempt < 2:
                time.sleep(1)
                continue
            print("ledger-lock: git failed: " + err.strip(), file=sys.stderr)
            return 3
    except (TimeoutError, OSError) as e:
        print(f"ledger-lock: {e}", file=sys.stderr)
        return 3
    finally:
        for fd in held.values():
            release(fd)


def cmd_retry_count(a):
    pre = SUBJECT.format(a.task)
    subjects = git(a.repo, "log", "-500", "--format=%s", "HEAD").stdout.decode("utf-8", "replace").splitlines()
    print(sum(1 for s in subjects if s == pre or s.startswith(pre + " (retry ")))
    return 0


def cmd_tolerated(a):
    paths = [ln for ln in sys.stdin.read().split("\n") if ln]
    return 0 if all(_tolerated(p) in ("jsonl", "index", "new") for p in paths) else 1


def cmd_verify_new_delta(a):
    """Object-backed NEW-ONLY exemption, not a path-name-only approval for arbitrary mutations."""
    def checked(*args):
        result = git(a.repo, *args)
        if result.returncode:
            raise ValueError("git query failed: " + " ".join(args))
        return result.stdout
    try:
        base = checked("rev-parse", "--verify", "--end-of-options", a.base + "^{tree}").decode().strip()
        head = checked("rev-parse", "--verify", "--end-of-options", a.head + "^{tree}").decode().strip()
        for raw in checked("diff", "--no-renames", "--name-only", "-z", base, head, "--").split(b"\0"):
            if not raw:
                continue
            path = raw.decode("utf-8", "strict")
            if _tolerated(path) != "new":
                print("REFUSE: not new-only bookkeeping: " + path, file=sys.stderr)
                return 1
            # Literal pathspecs and NUL output prevent wildcards/newlines from selecting other paths.
            old = checked("ls-tree", "-z", base, "--", ":(literal)" + path)
            new = checked("ls-tree", "-z", head, "--", ":(literal)" + path)
            if old or not new or new.count(b"\0") != 1:
                return 1
            meta, actual = new[:-1].split(b"\t", 1)
            mode, kind, oid = meta.split()
            if actual != raw or (mode, kind) != (b"100644", b"blob"):
                return 1
            if path.startswith(EVENTS_PREFIX) and not _event_blob_ok(path, checked("cat-file", "blob", oid.decode())):
                return 1
        return 0
    except (ValueError, OSError, UnicodeError) as e:
        print(f"UNKNOWN: cannot verify bookkeeping delta: {e}", file=sys.stderr)
        return 3


def cmd_append(a):
    if _team_mode():
        print("REFUSE: team mode writes new immutable events, never aggregate appends", file=sys.stderr)
        return 2
    line = sys.stdin.buffer.read().decode("utf-8")
    if line.endswith("\n"):
        line = line[:-1]
    try:
        append_line(a.path, line)
    except (OSError, ValueError, TimeoutError) as e:
        print(f"ledger-lock: append to {a.path} failed: {e}", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------- selfcheck
def _run(*args, input=None, env=None):
    return subprocess.run([sys.executable, os.path.abspath(__file__), *args], input=input,
                          capture_output=True, text=True, env=env)


def _repo(d):
    subprocess.run(["git", "init", "-q", "-b", "main", d], check=True)
    git(d, "config", "user.email", "t@t.com"); git(d, "config", "user.name", "t")
    git(d, "config", "commit.gpgsign", "false")
    os.makedirs(os.path.join(d, "audit"))
    for rel, txt in (("audit/metrics.jsonl", '{"n":0}\n'), ("decisions.jsonl", '{"d":0}\n'),
                     ("audit/INDEX.md", "idx\n"), ("code.txt", "x\n")):
        with open(os.path.join(d, rel), "w") as f:
            f.write(txt)
    git(d, "add", "--", "audit/metrics.jsonl", "decisions.jsonl", "audit/INDEX.md", "code.txt")
    git(d, "commit", "-q", "-m", "init")
    return d


def _w(d, rel, txt, mode="a"):
    p = os.path.join(d, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, mode) as f:
        f.write(txt)


def _appender(args):
    path, tag, n = args
    for i in range(n):
        r = _run("append", "--path", path, input=json.dumps({"w": tag, "i": i}))
        assert r.returncode == 0, r.stderr


def selfcheck():
    import shutil
    from concurrent.futures import ThreadPoolExecutor
    root = tempfile.mkdtemp(prefix="ledger-lock-selfcheck-")
    try:
        # 1. parallel appenders: 12 x 25, every line exactly once, valid JSON, no interleaving
        L = os.path.join(root, "p", "x.jsonl")
        with ThreadPoolExecutor(12) as ex:
            list(ex.map(_appender, [(L, w, 25) for w in range(12)]))
        lines = open(L).read().split("\n")
        assert lines.pop() == "", "file must end in newline"
        got = sorted((json.loads(x)["w"], json.loads(x)["i"]) for x in lines)
        assert got == [(w, i) for w in range(12) for i in range(25)], "lost/duplicated/torn append"
        assert _run("append", "--path", L, input="a\nb").returncode == 1, "embedded newline must be rejected"

        # 1b. tolerated: committable ledger paths only (locks, foreign files, mixed lists refuse)
        ok = lambda txt: _run("tolerated", input=txt).returncode
        assert ok("audit/metrics.jsonl\naudit/flow/x.md\naudit/INDEX.md\n") == 0 and ok("") == 0
        assert ok("audit/metrics.jsonl\nbin/x.sh\n") == 1 and ok("audit/metrics.jsonl.lock\n") == 1 and ok("audit/flow/../x.md\n") == 1
        # team-mode event store: new event files are tolerated dirt
        assert ok("audit/events/metrics/20260101T000000Z-h-abc123.json\n") == 0
        assert ok("audit/events/metrics/x.json\nbin/x.sh\n") == 1
        assert ok("audit/events/metrics/sub/x.json\n") == 1 and ok("audit/events/../x.json\n") == 1

        # 2. lock timeout: loud, bounded, nonzero, nothing written
        T = os.path.join(root, "t.jsonl")
        fd = acquire(T + ".lock")
        t0 = time.monotonic()
        r = _run("append", "--path", T, input="{}", env=dict(os.environ, SM_LEDGER_LOCK_TIMEOUT="0.5"))
        assert r.returncode == 1 and "SM_LEDGER_LOCK_TIMEOUT" in r.stderr and time.monotonic() - t0 < 10, r
        assert not os.path.exists(T), "timed-out append must not write"
        release(fd)

        # 3. classification matrix
        def case(name, setup, want_other):
            d = _repo(os.path.join(root, "c-" + name))
            setup(d)
            r = _run("dirt", "--repo", d)
            assert (r.returncode == 1) == want_other, (name, r.stdout, r.stderr)
            return d, r.stdout

        def ledger_only(d):
            _w(d, "audit/metrics.jsonl", '{"n":1}\n'); _w(d, "decisions.jsonl", '{"d":1}\n')
            _w(d, "audit/flow/a-b.md", "x"); _w(d, "audit/INDEX.md", "new\n", "w")
            _w(d, "audit/INDEX.md.lock", ""); _w(d, "audit/reviews/r.json", "{}")
        d, out = case("ledger", ledger_only, False)
        assert "LEDGER audit/metrics.jsonl" in out and "LEDGER audit/INDEX.md.lock" in out, out
        case("clean", lambda d: None, False)
        case("mixed", lambda d: (_w(d, "audit/metrics.jsonl", '{"n":1}\n'), _w(d, "code.txt", "y")), True)
        case("deleted", lambda d: os.remove(os.path.join(d, "audit/metrics.jsonl")), True)
        case("rewrite", lambda d: _w(d, "audit/metrics.jsonl", '{"n":9}\n', "w"), True)
        case("truncate", lambda d: _w(d, "decisions.jsonl", "", "w"), True)
        case("torn", lambda d: _w(d, "audit/metrics.jsonl", '{"n":1'), True)
        case("badjson", lambda d: _w(d, "audit/metrics.jsonl", 'nope\n'), True)
        case("untracked-badjson", lambda d: _w(d, "audit/lens-coverage.jsonl", 'nope\n'), True)
        case("untracked-ok", lambda d: _w(d, "audit/lens-coverage.jsonl", '{"a":1}\n'), False)
        case("unknown", lambda d: _w(d, "audit/other.txt", "x"), True)
        case("case", lambda d: _w(d, "audit/Merge-Ledger.jsonl", '{"n":1}\n'), True)
        case("badname", lambda d: _w(d, "audit/flow/a b.md", "x"), True)
        case("dotdot", lambda d: _w(d, "audit/flow/a..b.md", "x"), True)
        case("nested", lambda d: _w(d, "audit/flow/sub/a.md", "x"), True)
        case("badext", lambda d: _w(d, "audit/flow/a.txt", "x"), True)
        case("lock-unknown", lambda d: _w(d, "audit/foo.jsonl.lock", ""), True)
        case("index-modified", lambda d: _w(d, "audit/INDEX.md", "more\n"), False)

        def sym(d):
            os.remove(os.path.join(d, "decisions.jsonl")); os.symlink("code.txt", os.path.join(d, "decisions.jsonl"))
        case("symlink-tracked", sym, True)
        case("symlink-new", lambda d: os.symlink("code.txt", os.path.join(d, "audit/lens-coverage.jsonl")), True)

        def symdir(d):
            os.makedirs(os.path.join(d, "elsewhere")); os.symlink("../elsewhere", os.path.join(d, "audit/flow"))
            _w(d, "elsewhere/a.md", "x")
        case("symlink-dir", symdir, True)
        case("renamed", lambda d: git(d, "mv", "decisions.jsonl", "audit/metrics2.jsonl"), True)

        def modflow(d):
            _w(d, "audit/flow/a.md", "x"); git(d, "add", "--", "audit/flow/a.md"); git(d, "commit", "-q", "-m", "f")
            _w(d, "audit/flow/a.md", "y")
        case("flow-modified", modflow, True)
        # 3b. team-mode (SM_TEAM_MODE=1) event store: audit/events/<kind>/<id>.json is NEW-ONLY
        # dirt (tolerated + committable like flow/decision/reviews, content must be one valid JSON
        # line), never rewritable. Nesting/traversal/bad names refuse.
        case("events-new", lambda d: _w(d, "audit/events/metrics/20260101T000000Z-h-abc123.json", '{"event_kind":"metrics","event_id":"20260101T000000Z-h-abc123","n":1}\n'), False)
        case("events-badjson", lambda d: _w(d, "audit/events/metrics/20260101T000000Z-h-bad.json", "{nope\n"), True)
        case("events-nested", lambda d: _w(d, "audit/events/metrics/sub/x.json", "{}"), True)
        case("events-dotdot", lambda d: _w(d, "audit/events/m/../x.json", "{}"), True)
        case("events-badname", lambda d: _w(d, "audit/events/metrics/bad name.json", "{}"), True)
        case("events-badext", lambda d: _w(d, "audit/events/metrics/x.txt", "x"), True)

        def modev(d):
            _w(d, "audit/events/metrics/20260101T000000Z-h-abc123.json", '{"n":1}\n')
            git(d, "add", "--", "audit/events"); git(d, "commit", "-q", "-m", "e")
            _w(d, "audit/events/metrics/20260101T000000Z-h-abc123.json", '{"n":9}\n')
        case("events-rewritten", modev, True)
        d, out = case("exclude", lambda d: _w(d, "state/lock/pid", "1"), True)
        assert _run("dirt", "--repo", d, "--exclude", "state/lock").returncode == 0
        assert _run("dirt", "--repo", d, "--exclude", "state/loc").returncode == 1, "exclude is path-exact, not a string prefix"
        d = _repo(os.path.join(root, "sub"))  # R is a subdirectory of the toplevel -> --show-prefix honoured
        sub = os.path.join(d, "proj"); os.makedirs(os.path.join(sub, "audit"))
        _w(sub, "audit/metrics.jsonl", '{"n":1}\n')
        assert _run("dirt", "--repo", sub).returncode == 0

        # subdirectory --repo, repository-wide refusal: (a) ledger-only -> committed under proj/; (b) + unrelated ROOT
        # change -> refuse, nothing committed/staged; (c) + unrelated change INSIDE the subdir -> refuse.
        def subrepo(name, extra=None):
            d = _repo(os.path.join(root, name)); s = os.path.join(d, "proj")
            _w(s, "audit/metrics.jsonl", '{"n":1}\n')
            if extra:
                extra(d, s)
            return d, s, git(d, "rev-parse", "HEAD").stdout, git(d, "diff", "--cached", "--name-only").stdout
        d, s, _, _ = subrepo("sub-a")
        r = _run("commit", "--repo", s, "--message", "audit: sub")
        assert r.returncode == 0 and git(d, "show", "--name-only", "--format=", "HEAD").stdout.decode().split() == ["proj/audit/metrics.jsonl"], r
        for name, extra in (("sub-b", lambda d, s: _w(d, "code.txt", "changed\n")), ("sub-c", lambda d, s: _w(s, "other.txt", "x"))):
            d, s, head0, idx0 = subrepo(name, extra)
            assert _run("dirt", "--repo", s).returncode == 1, name
            r = _run("commit", "--repo", s, "--message", "audit: sub")
            assert r.returncode == 1 and "OTHER" in r.stdout, (name, r)
            assert git(d, "rev-parse", "HEAD").stdout == head0 and git(d, "diff", "--cached", "--name-only").stdout == idx0, name
            assert open(os.path.join(s, "audit/metrics.jsonl")).read() == '{"n":1}\n', name
        # --exclude is R-relative: excluding the subdir's own state dir works, a same-named ROOT path does not
        d, s, _, _ = subrepo("sub-x", lambda d, s: (_w(s, "state/pid", "1"), _w(d, "state/pid", "1")))
        assert _run("dirt", "--repo", s, "--exclude", "state").returncode == 1, "root-level state/ must still count as OTHER"

        # 4. commit: explicit paths only; mixed dirt refuses BEFORE touching anything
        d = _repo(os.path.join(root, "k1"))
        _w(d, "audit/metrics.jsonl", '{"n":1}\n'); _w(d, "audit/flow/f.md", "x"); _w(d, "audit/INDEX.md.lock", "")
        head0 = git(d, "rev-parse", "HEAD").stdout
        r = _run("commit", "--repo", d, "--message", "audit: one")
        assert r.returncode == 0, r
        files = git(d, "show", "--name-only", "--format=", "HEAD").stdout.decode().split()
        assert sorted(files) == ["audit/flow/f.md", "audit/metrics.jsonl"], files
        assert git(d, "rev-parse", "HEAD").stdout != head0 and r.stdout.strip() == git(d, "rev-parse", "HEAD").stdout.decode().strip()
        assert "audit/INDEX.md.lock" in git(d, "status", "--porcelain").stdout.decode(), "lock sibling must stay uncommitted"
        assert _run("commit", "--repo", d, "--message", "again").returncode == 0
        assert git(d, "rev-parse", "HEAD").stdout.decode().strip() == r.stdout.strip(), "nothing to commit -> no commit"
        d = _repo(os.path.join(root, "k2"))
        _w(d, "audit/metrics.jsonl", '{"n":1}\n'); _w(d, "code.txt", "staged\n"); git(d, "add", "--", "code.txt")
        head0 = git(d, "rev-parse", "HEAD").stdout; idx0 = git(d, "diff", "--cached", "--name-only").stdout
        r = _run("commit", "--repo", d, "--message", "m")
        assert r.returncode == 1 and "OTHER" in r.stdout, r
        assert git(d, "rev-parse", "HEAD").stdout == head0 and git(d, "diff", "--cached", "--name-only").stdout == idx0
        assert open(os.path.join(d, "audit/metrics.jsonl")).read().endswith('{"n":1}\n')
        # retry-count counts only this task's subjects
        d = _repo(os.path.join(root, "k3"))
        for n, subj in enumerate(("foo merge", "foo merge (retry 1)", "foo-bar merge")):
            _w(d, "decisions.jsonl", '{"d":%d}\n' % (n + 5))
            assert _run("commit", "--repo", d, "--message", "audit: ledgers right before " + subj).returncode == 0
        assert _run("retry-count", "--repo", d, "--task", "foo").stdout.strip() == "2"
        assert _run("retry-count", "--repo", d, "--task", "zzz").stdout.strip() == "0"
        # commit lock timeout is loud and leaves the repo alone
        _w(d, "decisions.jsonl", '{"d":9}\n'); fd = acquire(os.path.join(d, "decisions.jsonl.lock"))
        head0 = git(d, "rev-parse", "HEAD").stdout
        r = _run("commit", "--repo", d, "--message", "m", env=dict(os.environ, SM_LEDGER_LOCK_TIMEOUT="0.3"))
        release(fd)
        assert r.returncode == 3 and "SM_LEDGER_LOCK_TIMEOUT" in r.stderr and git(d, "rev-parse", "HEAD").stdout == head0, r

        # 5. commit under concurrent appenders loses no line and commits no torn line
        d = _repo(os.path.join(root, "k4"))
        M = os.path.join(d, "audit/metrics.jsonl")
        with ThreadPoolExecutor(6) as ex:
            futs = [ex.submit(_appender, (M, w, 40)) for w in range(5)]
            while not all(f.done() for f in futs):
                assert _run("commit", "--repo", d, "--message", "audit: c").returncode == 0
            [f.result() for f in futs]
        final = open(M, "rb").read()
        recs = [json.loads(x) for x in final.decode().split("\n")[:-1]]
        assert sorted((x.get("w", -1), x.get("i", -1)) for x in recs) == sorted([(-1, -1)] + [(w, i) for w in range(5) for i in range(40)])
        shas = git(d, "log", "--format=%H", "--", "audit/metrics.jsonl").stdout.decode().split()
        assert len(shas) > 1, "expected at least one audit commit while appenders ran"
        for sha in shas:
            blob = git(d, "show", f"{sha}:audit/metrics.jsonl").stdout
            assert final.startswith(blob) and blob.endswith(b"\n"), "committed blob must be a whole-line prefix"
        assert _run("commit", "--repo", d, "--message", "audit: final").returncode == 0
        assert git(d, "show", "HEAD:audit/metrics.jsonl").stdout == final, "HEAD must hold every line once"
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("ok")


def main(argv):
    import argparse
    try:
        _team_mode()
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    if argv and argv[0] in ("selfcheck", "--selfcheck"):
        os.environ["SM_TEAM_MODE"] = "0"  # diagnostic fixtures exercise the frozen legacy contract
        selfcheck()
        return 0
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("append"); s.add_argument("--path", required=True)
    for name in ("dirt", "commit"):
        s = sub.add_parser(name); s.add_argument("--repo", required=True)
        s.add_argument("--exclude", action="append", default=[])
        if name == "commit":
            s.add_argument("--message", required=True)
    s = sub.add_parser("retry-count"); s.add_argument("--repo", required=True); s.add_argument("--task", required=True)
    sub.add_parser("tolerated")
    s = sub.add_parser("verify-new-delta")
    s.add_argument("--repo", required=True); s.add_argument("--base", required=True); s.add_argument("--head", required=True)
    a = p.parse_args(argv)
    return {"append": cmd_append, "verify-new-delta": cmd_verify_new_delta, "dirt": cmd_dirt, "commit": cmd_commit, "retry-count": cmd_retry_count, "tolerated": cmd_tolerated}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
