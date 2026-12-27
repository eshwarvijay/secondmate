#!/usr/bin/env python3
"""team-events.py -- the one place for Secondmate's team-mode (SM_TEAM_MODE=1) shared event store.

  team-events.py write --kind KIND            one JSON object on stdin -> ONE NEW immutable event file
                                              audit/events/<kind>/<unique-id>.json (created with
                                              O_EXCL semantics via link(2): an existing record can
                                              NEVER be overwritten); prints the created path to STDERR
                                              (so pipeline writers like log-round.sh keep a clean stdout)
  team-events.py read  --kind KIND [--legacy PATH] [--events-only] [--lenient]
                                              robust reader: legacy aggregate JSONL lines (PATH, in file
                                              order) followed by event records (sorted by event-id ->
                                              chronological), deduped by event_id, one JSON line each on
                                              stdout. FAIL CLOSED by default: any corrupt/unreadable/
                                              symlinked/misnamed record -> exit 1, no output. --lenient
                                              (advisory data only, e.g. lesson feedback) skips them with
                                              a stderr warning and exit 0.
  team-events.py mode                         prints 1 (SM_TEAM_MODE=1) or 0 (unset/""/0); any OTHER
                                              value exits 2 -- never silently treated as legacy.
  team-events.py selfcheck                    real roundtrips through write/read + the safety rejections

WHY THIS EXISTS (the multi-clone problem it solves): Secondmate's legacy shared bookkeeping is a
set of AGGREGATE files -- audit/metrics.jsonl, audit/lens-coverage.jsonl, decisions.jsonl,
audit/INDEX.md -- that every checkout of the same repo appends to or rewrites in place. Two clones
of one repo (two laptops, two worktrees) each hold their OWN copy of those files, so concurrent
appends land in different physical files and every merge re-converges them by hand (or silently
drops one side); a regenerated audit/INDEX.md conflicts structurally on every merge. Team mode
replaces those SHARED-FILE writes with APPEND-BY-CREATE event records: one uniquely named immutable
JSON file per record under audit/events/<kind>/, so independent clones produce disjoint new files
that git merges with zero conflicts and zero lost records -- while every reader combines the legacy
aggregate history (still read, never rewritten) with the new event records.

Opt-in: SM_TEAM_MODE=1 switches the bookkeeping WRITERS (log-round.sh, hold.py, audit-log.py's
index, verdict.py lens coverage, lesson-lookup.py tag/propose) onto this store; unset/""/0 keeps
legacy behavior; any other value is a hard error (exit 2), never a silent legacy fallback. This
tool's write/read are mode-neutral (writers decide whether to route here) but REFUSE an invalid
SM_TEAM_MODE value (exit 2 / TeamEventError) before touching the filesystem. A failed team-mode write
fails the command; it never falls back to an aggregate legacy write.

Layout (defaults; SM_TEAM_EVENTS_DIR overrides the root, SM_AUDIT_DIR relocates the audit dir):
  audit/events/<kind>/<unique-id>.json    one immutable event record per file

Event id: "<UTC ts>Z-<host>-<uuid4 hex>" (full 128-bit uuid4), e.g.
20261218T193012Z-macbookpro-3f2a9b81c0d44e0a8b1d6c2e7f905a13 -- unique across machines by
construction, filename-safe, timestamp-prefixed so filename sort order is chronological. A valid
event file's stem MUST equal its own event_id (a renamed/copied file is corrupt, never a second
record).

Safety: the default (relative-to-CWD) event path is walked component-by-component with lstat --
a symlink planted anywhere below the CWD on the way to audit/events/<kind> (audit -> elsewhere,
audit/events -> elsewhere, ...) is REFUSED, never written through (the same class of defense
ledger-lock.py's _regular() applies to ledger paths). An explicitly configured absolute root
(SM_TEAM_EVENTS_DIR / SM_AUDIT_DIR) is operator-chosen, same trust level as SM_HOLD_LEDGER
today; its final root and kind dir are still refused if they are themselves symlinks. Writes are
temp-file + fsync + link(2): the final name appears ATOMICALLY and COMPLETE, or not at all, and
link(2) fails loudly on an existing name -- a record can never be overwritten or half-written.
"""
import argparse
import json
import os
import pathlib
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True  # sibling scripts import this in-place; never litter bin/__pycache__

_KIND_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,31}\Z")


class TeamEventError(Exception):
    """A refused operation (bad kind, symlinked path, unwritable store, ...). Never a silent fallback."""


def team_mode():
    """True iff SM_TEAM_MODE=1; False iff unset/""/"0". Any other value raises TeamEventError --
    a typo ("true", "yes", "2") must not silently route security-relevant writes to legacy files."""
    v = os.environ.get("SM_TEAM_MODE")
    if v in (None, "", "0"):
        return False
    if v == "1":
        return True
    raise TeamEventError(f"invalid SM_TEAM_MODE={v!r}: must be unset, 0, or 1")


def events_root():
    """Root of the event store. SM_TEAM_EVENTS_DIR wins, else <SM_AUDIT_DIR|audit>/events."""
    override = os.environ.get("SM_TEAM_EVENTS_DIR")
    if override:
        return pathlib.Path(override)
    return pathlib.Path(os.environ.get("SM_AUDIT_DIR", "audit")) / "events"


def _validate_kind(kind):
    if not isinstance(kind, str) or not _KIND_RE.match(kind):
        raise TeamEventError(f"invalid event kind {kind!r}: must match [a-z0-9][a-z0-9-]{{0,31}}")


def _host_component():
    """Filename-safe, short host tag for the event id -- unique across machines is the uuid's job;
    the host just makes ids debuggable. Degrades to 'host' for any weird hostname."""
    try:
        raw = (socket.gethostname() or "host").lower()
    except OSError:
        return "host"
    cleaned = re.sub(r"[^a-z0-9]", "", raw)[:16]
    return cleaned or "host"


def new_event_id():
    """Unique across machines (uuid4), filename-safe, timestamp-prefixed for chronological sort."""
    return "%sZ-%s-%s" % (time.strftime("%Y%m%dT%H%M%S", time.gmtime()), _host_component(), uuid.uuid4().hex)


def _check_relative_components(parts):
    """Walk the given RELATIVE path components from the CWD with lstat, refusing any symlink or
    non-directory component; stop at the first missing component (everything below it is created
    by us, so nothing below it can be a pre-planted symlink). This is the audit/ tree in the
    caller's working tree -- the exact surface a planted symlink attack lives on."""
    cur = pathlib.Path(".")
    for part in parts:
        cur = cur / part
        try:
            st = os.lstat(str(cur))
        except FileNotFoundError:
            return
        except OSError as e:
            raise TeamEventError(f"cannot inspect {cur}: {e}")
        if stat.S_ISLNK(st.st_mode):
            raise TeamEventError(
                f"refusing: {cur} is a symlink -- team-mode event paths must not traverse symlinks")
        if not stat.S_ISDIR(st.st_mode):
            raise TeamEventError(f"refusing: {cur} exists but is not a directory")


def path_state(path):
    """-> "present" if lstat(path) succeeds, "absent" if the path is CLEANLY missing. Raises
    TeamEventError when the path is missing only because an ANCESTOR is a broken/looping symlink, a
    non-directory (ENOTDIR) or uninspectable -- that is a blind spot, never "empty history". Valid
    ancestor symlinks (e.g. macOS /tmp -> /private/tmp) are fine; only the nearest existing ancestor
    is examined (stat follows the whole chain, so it must resolve to a directory)."""
    p = pathlib.Path(path)
    try:
        os.lstat(str(p))
        return "present"
    except FileNotFoundError:
        pass
    except OSError as e:
        raise TeamEventError(f"cannot inspect {p}: {e}")
    for anc in p.parents:
        try:
            os.lstat(str(anc))
        except FileNotFoundError:
            continue  # also missing: keep climbing to the nearest existing ancestor
        except OSError as e:
            raise TeamEventError(f"cannot inspect {anc} (ancestor of {p}): {e}")
        try:
            st = os.stat(str(anc))  # follows symlinks: a broken/looping one raises
        except OSError as e:
            raise TeamEventError(f"refusing: ancestor {anc} of {p} is a broken symlink or unreadable: {e}")
        if not stat.S_ISDIR(st.st_mode):
            raise TeamEventError(f"refusing: ancestor {anc} of {p} is not a directory")
        break
    return "absent"


def kind_dir(kind, create=False):
    """-> pathlib.Path of audit/events/<kind>/ (created if `create`). Refuses symlinked components
    on the default relative path (walked from the CWD); for an explicitly configured absolute root
    the root and kind dir themselves are still refused if they are symlinks. Returns None when
    `create` is False and the directory does not exist (the normal fresh state for a reader)."""
    _validate_kind(kind)
    root = events_root()
    kd = root / kind
    if not root.is_absolute():
        _check_relative_components(root.parts + (kind,))
    path_state(kd)  # a missing kd under a broken/non-directory ancestor refuses (never "absent")
    if create:
        try:
            kd.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise TeamEventError(f"cannot create event dir {kd}: {e}")
    # Fail-closed inspection (never Path.exists(), which swallows ENOTDIR etc.): only a clean ENOENT on
    # the kind dir means "absent". Symlink / non-directory / any other error refuses. Checked even on a
    # configured absolute root (post-mkdir, so a race-planted symlink is caught too).
    try:
        os.lstat(str(kd))
    except FileNotFoundError:
        if not create:
            # the root itself must still not be a symlink / non-directory
            try:
                rst = os.lstat(str(root))
            except FileNotFoundError:
                path_state(root)  # raises if an ancestor of root is a broken symlink
                return None
            except OSError as e:
                raise TeamEventError(f"cannot inspect {root}: {e}")
            if stat.S_ISLNK(rst.st_mode) or not stat.S_ISDIR(rst.st_mode):
                raise TeamEventError(f"refusing: {root} is a symlink or not a directory")
            return None
        raise TeamEventError(f"event dir {kd} vanished after creation")
    except OSError as e:
        raise TeamEventError(f"cannot inspect {kd}: {e}")
    for p in (kd, root):
        try:
            st = os.lstat(str(p))
        except OSError as e:
            raise TeamEventError(f"cannot inspect {p}: {e}")
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise TeamEventError(f"refusing: {p} is a symlink or not a directory")
    return kd


def write_event(kind, record):
    """Append ONE event record as a NEW immutable file under audit/events/<kind>/. Returns the
    created path. The record dict is stored verbatim plus its event_id; the file is created with
    link(2) from a same-directory temp, so (a) the final name appears atomically and complete, and
    (b) an already-existing name can never be overwritten. Never falls back to any legacy write."""
    _validate_kind(kind)
    team_mode()  # invalid SM_TEAM_MODE refuses BEFORE any mkdir/temp/write, for every caller
    if not isinstance(record, dict):
        raise TeamEventError("event record must be a JSON object")
    d = kind_dir(kind, create=True)
    last_err = None
    for _attempt in range(5):
        eid = new_event_id()
        path = d / (eid + ".json")
        payload = dict(record)
        payload["event_id"] = eid
        payload["event_kind"] = kind
        data = (json.dumps(payload) + "\n").encode("utf-8")
        fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.link(tmp, str(path))  # fails EEXIST rather than ever overwriting
        except FileExistsError:
            last_err = f"event id collision on {path.name}"
            continue  # a fresh uuid on the next attempt; existing record left untouched
        except OSError as e:
            raise TeamEventError(f"cannot create event file in {d}: {e}")
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return path
    raise TeamEventError(f"could not allocate a free event id after 5 attempts: {last_err}")


def iter_events(kind, strict=True):
    """-> (records, bad_count): event records for one kind, sorted by filename (= chronological).
    Bad = unreadable, unparseable, non-object, symlinked, missing event_id, event_id != filename stem,
    or event_kind != kind. strict (default, FAIL CLOSED): raise TeamEventError on the first bad
    record. Non-strict: warn on stderr, exclude, count."""
    bad = 0
    records = []
    try:
        d = kind_dir(kind, create=False)
    except TeamEventError as e:
        if strict:
            raise
        sys.stderr.write(f"team-events: WARNING: {e}\n")
        return [], 1
    if d is None:
        return [], 0
    try:
        with os.scandir(str(d)) as it:   # propagates errors (unlike Path.glob, which swallows them)
            names = sorted(d / e.name for e in it if e.name.endswith(".json"))
    except OSError as e:
        if strict:
            raise TeamEventError(f"cannot list {d}: {e}")
        sys.stderr.write(f"team-events: WARNING: cannot list {d}: {e}\n")
        return [], 1
    for p in names:
        try:
            st = os.lstat(str(p))
            if stat.S_ISLNK(st.st_mode):
                raise ValueError("event file is a symlink")
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("event is not a regular file")
            rec = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(rec, dict) or not isinstance(rec.get("event_id"), str):
                raise ValueError("not a JSON object with an event_id")
            if rec["event_id"] != p.stem:
                raise ValueError("event_id does not match filename")
            if rec.get("event_kind") != kind:
                raise ValueError("event_kind does not match directory")
        except (OSError, ValueError) as e:
            if strict:
                raise TeamEventError(f"corrupt event file {p}: {e}")
            bad += 1
            sys.stderr.write(f"team-events: WARNING: corrupt event file {p}: {e} -- excluded\n")
            continue
        records.append(rec)
    return records, bad


def read_legacy_jsonl(path, strict=False):
    """-> (records, bad_count) from a legacy aggregate JSONL. A CLEANLY missing file (ordinary
    missing directories included) = the normal fresh state -> ([], 0). Strict (fail closed) raises
    TeamEventError on: invalid UTF-8 / corrupt lines, a broken symlink (file or any ancestor),
    ENOTDIR, unreadable or non-regular file. Non-strict warns+counts (and excludes) instead."""
    p = pathlib.Path(path)
    bad = 0
    records = []

    def _blind(msg):
        if strict:
            raise TeamEventError(msg)
        sys.stderr.write(f"team-events: WARNING: {msg} -- excluded\n")
        return [], 1

    try:
        st = os.stat(str(p))
        if not stat.S_ISREG(st.st_mode):
            return _blind(f"legacy ledger {p} is not a regular file")
        data = p.read_bytes()
    except FileNotFoundError:
        try:
            state = path_state(p)  # raises on broken ancestor symlink / ENOTDIR ancestor
        except TeamEventError as e:
            return _blind(str(e))
        if state == "present":
            return _blind(f"legacy ledger {p} is a broken symlink")
        return [], 0
    except OSError as e:
        return _blind(f"cannot read legacy ledger {p}: {e}")
    for lineno, raw in enumerate(data.splitlines(), 1):
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw.decode("utf-8"))   # strict UTF-8 per line; never errors=replace
            if not isinstance(rec, dict):
                raise ValueError("not a JSON object")
        except ValueError as e:   # includes UnicodeDecodeError
            if strict:
                raise TeamEventError(f"corrupt legacy line {p}:{lineno}: {e}")
            bad += 1
            sys.stderr.write(f"team-events: WARNING: corrupt legacy line {p}:{lineno}: {e} -- excluded\n")
            continue
        records.append(rec)
    return records, bad


def combined(kind, legacy_path=None, strict=True):
    """-> (records, bad_count): legacy aggregate history (file order) followed by event records
    (chronological), deduped by event_id. No logical-key dedup: a second record with the same
    ev/id is NEVER silently dropped here (callers that care, e.g. hold.py, detect conflicts).
    strict (default) fails closed on any corrupt record."""
    legacy, bad = read_legacy_jsonl(legacy_path, strict) if legacy_path else ([], 0)
    events, ebad = iter_events(kind, strict)
    seen = set()
    out = list(legacy)
    for rec in events:
        if rec["event_id"] in seen:
            continue
        seen.add(rec["event_id"])
        out.append(rec)
    return out, bad + ebad


# ---------------------------------------------------------------- CLI
def cmd_write(args):
    try:
        team_mode()   # validate BEFORE reading stdin or touching the filesystem
    except TeamEventError as e:
        print(f"team-events: {e}", file=sys.stderr)
        return 2
    line = sys.stdin.read()
    try:
        rec = json.loads(line)
    except ValueError as e:
        print(f"team-events: stdin is not one JSON object: {e}", file=sys.stderr)
        return 2
    try:
        path = write_event(args.kind, rec)
    except (TeamEventError, OSError) as e:
        print(f"team-events: write --kind {args.kind} failed: {e}", file=sys.stderr)
        return 1
    print(str(path), file=sys.stderr)  # stderr: pipeline writers keep a clean stdout
    return 0


def cmd_read(args):
    try:
        team_mode()
    except TeamEventError as e:
        print(f"team-events: {e}", file=sys.stderr)
        return 2
    try:
        strict = not args.lenient
        if args.events_only:
            records, bad = iter_events(args.kind, strict)
        else:
            records, bad = combined(args.kind, args.legacy, strict)
    except (TeamEventError, OSError) as e:
        print(f"team-events: read --kind {args.kind} failed: {e}", file=sys.stderr)
        return 1
    for rec in records:
        print(json.dumps(rec))
    if bad:
        print(f"team-events: WARNING: {bad} corrupt record(s) excluded", file=sys.stderr)
    return 0


def cmd_mode(_args):
    try:
        print("1" if team_mode() else "0")
    except TeamEventError as e:
        print(f"team-events: {e}", file=sys.stderr)
        return 2
    return 0


def _run_cli(argv, input=""):
    import subprocess
    return subprocess.run([sys.executable, os.path.abspath(__file__), *argv],
                          input=input, capture_output=True, text=True)


def selfcheck():
    import shutil
    tmp = tempfile.mkdtemp(prefix="team-events-selfcheck-")
    orig = {k: os.environ.get(k) for k in ("SM_TEAM_EVENTS_DIR", "SM_AUDIT_DIR", "SM_TEAM_MODE")}
    try:
        os.environ["SM_TEAM_MODE"] = "0"   # hermetic: the selfcheck sets its OWN valid mode
        root = os.path.join(tmp, "audit", "events")
        os.environ["SM_TEAM_EVENTS_DIR"] = root

        # write/read roundtrip through the REAL CLI, with the emitted path on stderr
        r = _run_cli(["write", "--kind", "metrics"], input='{"probe": "first"}')
        assert r.returncode == 0, r.stderr
        assert r.stdout == "", "write must keep stdout clean (emits its path on stderr)"
        path1 = r.stderr.strip()
        assert path1.endswith(".json") and os.path.isfile(path1), path1
        rec1 = json.loads(open(path1).read())
        assert rec1["event_kind"] == "metrics" and rec1["event_id"] in path1
        r = _run_cli(["write", "--kind", "metrics"], input='{"probe": "second"}')
        path2 = r.stderr.strip()
        assert path1 != path2, "two writes must produce two distinct event files (unique ids)"

        # rapid same-second writes: all ids distinct, none overwritten
        for _ in range(10):
            r = _run_cli(["write", "--kind", "metrics"], input='{"probe": "bulk"}')
            assert r.returncode == 0, r.stderr
        r = _run_cli(["read", "--kind", "metrics", "--events-only"])
        assert r.returncode == 0, r.stderr
        events = [json.loads(x) for x in r.stdout.splitlines()]
        assert len(events) == 12 and len({e["event_id"] for e in events}) == 12, \
            "12 writes must yield 12 distinct events with no double count"

        # robust reader: legacy history + events, dedup by event_id, legacy first
        legacy = os.path.join(tmp, "metrics.jsonl")
        with open(legacy, "w") as f:
            f.write(json.dumps({"ts": "2026-01-01T00:00:00", "task": "legacy-a", "round": 1}) + "\n")
        r = _run_cli(["read", "--kind", "metrics", "--legacy", legacy])
        assert r.returncode == 0, r.stderr
        got = [json.loads(x) for x in r.stdout.splitlines()]
        assert got[0]["task"] == "legacy-a", "legacy history must be read first, never discarded"
        assert len(got) == 13 and len({e.get("event_id", "L") for e in got}) == 13

        # a copied/renamed event file (stem != event_id) is corrupt: strict read fails CLOSED,
        # lenient read excludes it (no double count)
        dup = os.path.dirname(path1)
        src = json.loads(open(path1).read())
        with open(os.path.join(dup, "20260101T000000Z-host-copy.json"), "w") as f:
            f.write(json.dumps(src) + "\n")
        r = _run_cli(["read", "--kind", "metrics", "--legacy", legacy])
        assert r.returncode == 1 and r.stdout == "" and "does not match filename" in r.stderr, \
            "strict reader must fail closed on a misnamed/copied event"
        r = _run_cli(["read", "--kind", "metrics", "--legacy", legacy, "--lenient"])
        got = [json.loads(x) for x in r.stdout.splitlines()]
        assert r.returncode == 0 and len(got) == 13, "lenient read counts a copied event once"
        os.unlink(os.path.join(dup, "20260101T000000Z-host-copy.json"))

        # corrupt event file: strict fails closed, lenient warns
        with open(os.path.join(dup, "20260101T000001Z-host-bad.json"), "w") as f:
            f.write("{not json")
        r = _run_cli(["read", "--kind", "metrics", "--legacy", legacy])
        assert r.returncode == 1 and "corrupt" in r.stderr
        r = _run_cli(["read", "--kind", "metrics", "--legacy", legacy, "--lenient"])
        assert r.returncode == 0 and "corrupt" in r.stderr
        os.unlink(os.path.join(dup, "20260101T000001Z-host-bad.json"))

        # mode: strict values
        for val, want in (("", 0), ("0", 0), ("1", 0), ("true", 2), ("2", 2)):
            r = subprocess.run([sys.executable, os.path.abspath(__file__), "mode"], capture_output=True,
                               text=True, env=dict(os.environ, SM_TEAM_MODE=val))
            assert r.returncode == want, (val, r.returncode, r.stderr)

        # a bad kind is refused before anything is touched
        r = _run_cli(["write", "--kind", "../evil"])
        assert r.returncode != 0, "kind must be validated"
        r = _run_cli(["write", "--kind", "Bad_Kind"])
        assert r.returncode != 0, "kind must be lowercase/dash only"

        # default (relative) path: a planted symlink below the CWD is refused, nothing written through
        os.environ.pop("SM_TEAM_EVENTS_DIR", None)
        os.environ.pop("SM_AUDIT_DIR", None)
        outside = os.path.join(tmp, "outside")
        os.makedirs(outside, exist_ok=True)
        work = os.path.join(tmp, "work")
        os.makedirs(os.path.join(work, "audit"), exist_ok=True)
        prev_cwd = os.getcwd()
        os.chdir(work)
        try:
            os.symlink(outside, "audit/events")
            r = subprocess.run([sys.executable, os.path.abspath(__file__), "write", "--kind", "metrics"],
                               input='{"a":1}', capture_output=True, text=True)
            assert r.returncode == 1 and "symlink" in r.stderr, \
                f"a symlinked audit/events must be refused loudly: {r.stdout} {r.stderr}"
            assert os.listdir(outside) == [], "nothing may be written through the symlink"
            os.unlink("audit/events")
            os.makedirs("audit/events")
            os.symlink(outside, "audit/events/metrics")
            r = subprocess.run([sys.executable, os.path.abspath(__file__), "write", "--kind", "metrics"],
                               input='{"a":1}', capture_output=True, text=True)
            assert r.returncode == 1 and "symlink" in r.stderr, "a symlinked kind dir must be refused"
            os.unlink("audit/events/metrics")
            # with the symlink gone the same write succeeds and lands inside the audit tree
            r = subprocess.run([sys.executable, os.path.abspath(__file__), "write", "--kind", "metrics"],
                               input='{"a":1}', capture_output=True, text=True)
            assert r.returncode == 0, r.stderr
            assert os.listdir("audit/events/metrics"), "event must land under audit/events/metrics"
        finally:
            os.chdir(prev_cwd)

        # in-process API: write_event returns the path; a forced id collision retries, never overwrites
        os.environ["SM_TEAM_EVENTS_DIR"] = root
        before = open(path1).read()
        global new_event_id
        real_new_event_id = new_event_id
        calls = [os.path.basename(path1)[:-5]]  # first attempt reuses an EXISTING event's id

        def _collide_once():
            if calls:
                return calls.pop(0)
            return real_new_event_id()

        new_event_id = _collide_once
        try:
            p = write_event("metrics", {"probe": "collision"})
        finally:
            new_event_id = real_new_event_id
        assert open(path1).read() == before, "an existing event record must never be overwritten"
        assert json.loads(open(str(p)).read())["probe"] == "collision"
        print("ok")
    finally:
        for k, v in orig.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv):
    p = argparse.ArgumentParser(description="team-mode (SM_TEAM_MODE=1) shared event store: "
                                            "immutable per-record files under audit/events/<kind>/")
    sub = p.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("write"); w.add_argument("--kind", required=True)
    r = sub.add_parser("read"); r.add_argument("--kind", required=True)
    r.add_argument("--legacy"); r.add_argument("--events-only", action="store_true")
    r.add_argument("--lenient", action="store_true")
    sub.add_parser("mode")
    sub.add_parser("selfcheck")
    args = p.parse_args(argv)
    if args.cmd == "write":
        return cmd_write(args)
    if args.cmd == "read":
        return cmd_read(args)
    if args.cmd == "mode":
        return cmd_mode(args)
    selfcheck()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
