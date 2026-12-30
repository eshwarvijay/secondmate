#!/usr/bin/env python3
# ponytail: append-only JSONL ledger, fcntl-locked -- same idiom as hold.py. No sqlite, no heartbeats,
# no compaction: this is a human-supervised batch tool, not a system processing thousands of tasks.
"""claim-ledger.py -- atomic task-id claims so concurrently-running sub-agent-supervisors (each in its own
git worktree) never work the same task at once.

SCOPE OF COORDINATION: this ledger is a LOCAL file (one clone / its worktrees on one machine). It does NOT
coordinate across laptops or clones. Cross-colleague ownership belongs in a shared system -- GitHub issue/PR
bodies with `Secondmate-Scope:` lines, compared read-only by bin/scope-overlap.py. A `conflicts` exit 0
here means only "no conflicting claim in THIS local ledger".

  claim-ledger.py claim   --task-id ID --owner LABEL [--scope K:KEY=OP]     -> claims ID iff no open claim
                                                                                exists; prints a --token the
                                                                                caller must save to release it.
                                                                                --scope optionally declares
                                                                                what the claim touches (see
                                                                                below); omitted entirely if
                                                                                --scope isn't given.
  claim-ledger.py release --task-id ID --owner LABEL --token TOK            -> closes ID's open claim, but
                                                                                ONLY if both --owner AND
                                                                                --token match the open claim
  claim-ledger.py steal   --task-id ID --owner LABEL --reason TXT           -> human-supervised override:
                          [--scope K:KEY=OP]                                  unconditionally closes whatever
                                                                                is open on ID (if anything) and
                                                                                reopens it under LABEL; no
                                                                                --token required to perform the
                                                                                steal itself (it's the escape
                                                                                hatch), but the new claim it
                                                                                opens gets its own fresh token.
                                                                                --scope is NEVER carried forward
                                                                                from whatever claim was stolen --
                                                                                the new claim starts unscoped
                                                                                unless the stealer supplies its
                                                                                own fresh --scope.
  claim-ledger.py conflicts --scope K:KEY=OP                                -> read-only: exits 1 (and prints
                                                                                one JSON line per hit) if any
                                                                                currently-open claim declares
                                                                                the SAME scope with an OPERATION
                                                                                in the opposite additive/
                                                                                destructive class; exits 0
                                                                                otherwise. Never appends to the
                                                                                ledger. A dispatcher calls this
                                                                                before launching a second
                                                                                concurrent sub-agent-supervisor
                                                                                to catch a destructive-vs-
                                                                                additive semantic collision
                                                                                today's textual-only merge-
                                                                                sequencer preflight can't see.
  claim-ledger.py status | list                                            -> lists all currently-open claims
                                                                                (owner/claimed_at/scope/op if
                                                                                declared -- never a token)
  claim-ledger.py token --task-id ID                                        -> prints the open claim's release
                                                                                token (read-only; nonzero + a
                                                                                message when no open claim)
  claim-ledger.py heartbeat --task-id ID [--owner LABEL] [--token TOK]      -> updates sidecar liveness timestamp
                                                                                for an open claim
  claim-ledger.py reap --stale-after DUR [--json]                           -> read-only advisory staleness check
                                                                                (exits 1 if stale claims exist, 0
                                                                                if none; NEVER auto-releases)
  claim-ledger.py selfcheck                                                -> asserts the fold + drives the
                                                                                real CLI paths

--scope's shape is KIND:KEY=OPERATION (e.g. `--scope symbol:PaymentService=replace`), one combined flag
so "scope declared without an operation" is unrepresentable. KIND:KEY is free text, exactly matched
(case-sensitive, no normalization, no fuzzy matching, ever) -- same posture as the existing free-text
--owner field. OPERATION must be one of two closed classes: ADDITIVE = {add, extend, modify} or
DESTRUCTIVE = {replace, remove, rename, migrate}. `conflicts` flags a hit only when an open claim's scope
string matches exactly AND its operation is in the OPPOSITE class from the one queried.

Ledger path resolution (first match wins):
  1. $SM_CLAIM_LEDGER, if set -- used exactly as given.
  2. $SM_LOOP_STATE/claims.jsonl, if $SM_LOOP_STATE is set.
  3. Otherwise, anchored to `git rev-parse --git-common-dir` (the one physical location every worktree of
     the same repo -- including the primary checkout -- agrees on; same mechanism bin/mark-maker.sh uses
     to distinguish primary vs. linked worktrees). Anchored at that common-dir's PARENT only when the
     common-dir's own basename is literally `.git` -- the normal case (a primary checkout's or linked
     worktree's shared .git directory). Anchored AT the common-dir itself in every OTHER case: a BARE
     repo (`--git-common-dir` resolves to '.', i.e. the bare repo's own directory, under some other
     basename) or a SUBMODULE (`--git-common-dir` resolves to something like '.git/modules/<name>' --
     basename is the submodule's own name, not '.git') -- otherwise two unrelated bare repos, or two
     submodules of the same superproject, would collide on the same arbitrary parent directory. This
     matters because every herdr-launched sub-agent-supervisor runs with its CWD set to its OWN linked
     worktree: a plain CWD-relative default would give each one an unshared ledger, defeating the entire
     point of this script. Falls back to a CWD-relative `.secondmate/claims.jsonl` (with a loud stderr
     warning) only if not inside a git repo at all.

Claim key is task-id -- this repo's convention is one task-id : one worktree : one branch (sm/<task-id>),
so task-id is the natural claim key. NOT a worktree path, NOT a PID.

No automated TTL/lease expiry or auto-release here, ever. Sidecar `heartbeat` timestamps and `reap --stale-after`
are strictly advisory visibility helpers for human/dispatcher watchdogs -- `reap` never modifies `claims.jsonl`
or releases/steals a claim. The only reclaim path remains `steal`, which is a mandatory-reason, human-supervised
override -- the CALLER (a dispatch loop) is responsible for checking real liveness via whatever mechanism fits its
runtime BEFORE ever invoking --steal.

Ownership on `release` is enforced with a real, unguessable secret (a `secrets.token_hex(16)` minted by
`claim`/`steal` and printed once), not just a caller-supplied --owner label a bug or a mislabeled caller
could trivially repeat -- --owner alone is kept only as a human-readable double-check, not the real gate.
"""
import json, sys, os, time, re, secrets, hmac, stat, subprocess, argparse, pathlib, contextlib, io, tempfile, shutil
try:
    import fcntl
except ImportError:  # non-Unix (e.g. Windows) -> best-effort, no locking
    fcntl = None

_SCRIPT_PATH = os.path.abspath(__file__)


def _team_mode():
    value = os.environ.get("SM_TEAM_MODE", "")
    if value not in ("", "0", "1"):
        print(f"invalid SM_TEAM_MODE={value!r}; want 0 or 1", file=sys.stderr)
        raise SystemExit(2)
    return value == "1"


_LEDGER_FALLBACK = False  # True when the default path degraded to the CWD-relative fallback
_FORCE_STRICT = False  # set by `status --json`: structured readers always use the strict history contract


def _strict():
    return _team_mode() or _FORCE_STRICT


def _unknown(message):
    print(f"UNKNOWN: claim ledger {message}; refusing", file=sys.stderr)
    raise SystemExit(3)


def _git_common_dir():
    """Validated absolute git-common-dir of the CWD repo, or None. Never trusts rc alone: older git
    (< 2.31) may exit 0 while echoing an unknown `--path-format=absolute` option back literally and then
    printing the relative dir -- so stdout must be exactly one line (no echoed option), and the resolved
    result must be an EXISTING directory. On echo/malformed/non-directory output retry plain once."""
    def query(argv):
        out = subprocess.run(argv, capture_output=True, text=True)
        if out.returncode != 0:
            return None
        lines = out.stdout.splitlines()
        if len(lines) != 1 or not lines[0].strip():
            return None  # empty, multi-line (echoed option + path) or otherwise malformed
        d = pathlib.Path(lines[0])
        if not d.is_absolute():
            d = pathlib.Path.cwd() / d
        d = d.resolve()
        return d if d.is_dir() else None
    return (query(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"])
            or query(["git", "rev-parse", "--git-common-dir"]))


def _default_ledger_path():
    """Resolve the ledger path when SM_CLAIM_LEDGER and SM_LOOP_STATE are both unset. Anchoring to plain
    CWD would defeat the entire point of this script: every herdr-launched sub-agent-supervisor runs with
    its CWD set to its OWN linked worktree, so two supervisors working the same repo would each get a
    different, unshared claims.jsonl and both 'succeed' at claiming the same task-id. `git rev-parse
    --git-common-dir` resolves to the ONE shared .git dir for the primary checkout AND every one of its
    linked worktrees (same primary-vs-worktree mechanism bin/mark-maker.sh uses) -- its parent is the one
    physical location every worktree of this repo agrees on, regardless of which one is the caller's CWD."""
    if __name__ == "__main__" and sys.argv[1:] in (["selfcheck"], ["--selfcheck"]):
        return pathlib.Path(".secondmate") / "claims.jsonl"
    if os.environ.get("SM_CLAIM_LEDGER"):
        return pathlib.Path(os.environ["SM_CLAIM_LEDGER"])
    if os.environ.get("SM_LOOP_STATE"):
        return pathlib.Path(os.environ["SM_LOOP_STATE"]) / "claims.jsonl"
    try:
        common_dir = _git_common_dir()
        if common_dir is not None:
            # Only take common_dir's PARENT when its own basename is literally '.git' -- the normal
            # case: a primary checkout's or linked worktree's shared .git directory, whose PARENT is
            # the one location every worktree of that repo agrees on. In every other case, anchor AT
            # common_dir itself instead:
            #   - a BARE repo: --git-common-dir resolves to '.', i.e. the bare repo's own directory,
            #     under some OTHER basename (the repo's own name) -- taking its parent would land
            #     outside the bare repo entirely, colliding with any unrelated sibling bare repo.
            #   - a SUBMODULE: --git-common-dir resolves to something like '.git/modules/<name>' --
            #     basename is the submodule's own name, not '.git'; taking its parent ('.git/modules/')
            #     would collide with every OTHER submodule of the same superproject.
            # One basename check covers both, with no extra `--is-bare-repository` subprocess call.
            anchor = common_dir if common_dir.name != ".git" else common_dir.parent
            return anchor / ".secondmate" / "claims.jsonl"
    except OSError:
        pass  # git not installed/found -- fall through to the loud-warning CWD-relative fallback below
    if _team_mode():
        _unknown("cannot resolve its shared git-common-dir (set an explicit SM_CLAIM_LEDGER outside git)")
    global _LEDGER_FALLBACK
    _LEDGER_FALLBACK = True
    sys.stderr.write(
        "WARNING: claim-ledger.py could not resolve a git-common-dir (not inside a git repo, or git not "
        "found) -- falling back to a CWD-relative ./.secondmate/claims.jsonl, which will NOT be shared "
        "across other worktrees/CWDs. Set SM_CLAIM_LEDGER to a shared path for real cross-worktree "
        "collision prevention.\n")
    return pathlib.Path(".secondmate") / "claims.jsonl"


LEDGER = _default_ledger_path()
_BAD = 0  # count of malformed/incomplete ledger lines seen by the last _recs()

# task-id must be a safe bare identifier: no path separators, no null bytes, no empty string, bounded
# length -- mirrors the defensive posture in plan-committee.sh's _claim_task_marker (path-traversal /
# symlink / self-name-matching bugs found and fixed there earlier this session).
_TASK_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")

# every REAL token is minted via secrets.token_hex(16) -- a 32-character lowercase hex string. A
# claimed/stolen record whose token doesn't match this exact shape (e.g. a NUL byte, which IS a
# non-empty string but which no real CLI could ever supply back as a --token argv value) is just as
# unwedgeable as a missing token, so it must be treated the same way: malformed, not a valid open claim.
_TOKEN_RE = re.compile(r"\A[0-9a-f]{32}\Z")

# --scope KIND:KEY=OPERATION -- one combined flag, not separate --scope/--operation flags, so "scope
# declared without an operation" is unrepresentable instead of needing an extra validation branch.
# KIND:KEY is free text like --owner (exact case-sensitive match only, never normalized/fuzzy-matched);
# OPERATION is validated against the closed ADDITIVE/DESTRUCTIVE enum below, not by this regex.
_SCOPE_RE = re.compile(r"\A(?P<scope>[^=]+:[^=]+)=(?P<operation>[A-Za-z]+)\Z")

ADDITIVE = {"add", "extend", "modify"}
DESTRUCTIVE = {"replace", "remove", "rename", "migrate"}


def _valid_task_id(task_id):
    return isinstance(task_id, str) and bool(_TASK_ID_RE.match(task_id))


def _tokens_match(expected, supplied):
    if not isinstance(expected, str) or not isinstance(supplied, str) or not expected:
        return False
    return hmac.compare_digest(
        expected.encode("utf-8", "surrogatepass"),
        supplied.encode("utf-8", "surrogatepass"),
    )


def _parse_scope(raw):
    """Parse a --scope KIND:KEY=OPERATION value. Exits (CLI-error posture, like _valid_task_id's
    caller) on a malformed shape or an OPERATION outside the closed additive/destructive enum."""
    m = _SCOPE_RE.match(raw)
    if not m:
        sys.exit(f"invalid --scope {raw!r}: must match KIND:KEY=OPERATION, e.g. "
                  f"symbol:PaymentService=replace")
    scope, operation = m.group("scope"), m.group("operation")
    if operation not in ADDITIVE and operation not in DESTRUCTIVE:
        sys.exit(f"invalid --scope operation {operation!r}: must be one of "
                 f"{sorted(ADDITIVE | DESTRUCTIVE)}")
    return scope, operation


_DURATION_RE = re.compile(r"\A([0-9]+)([smhd]?)\Z")


def _parse_duration_seconds(raw):
    if not isinstance(raw, str):
        return None
    m = _DURATION_RE.match(raw.strip())
    if not m:
        return None
    val = int(m.group(1))
    unit = m.group(2) or "s"
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    total = val * mult
    return total if total > 0 else None


def _normalize_rel_intent_path(raw_path):
    s = raw_path.strip().replace("\\", "/")
    s = re.sub(r"/+", "/", s)
    while s.startswith("./") or s.startswith("/"):
        s = s[2:] if s.startswith("./") else s[1:]
    s = s.rstrip("/")
    if not s:
        return None
    segs = []
    for seg in s.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            return None
        segs.append(seg)
    return "/".join(segs) if segs else None


def _normalize_intent_target(raw_target):
    t = raw_target.strip()
    if not t or "\x00" in t or "\n" in t or "\r" in t:
        return None
    if t.startswith("path:"):
        norm_p = _normalize_rel_intent_path(t[5:])
        return f"path:{norm_p}" if norm_p is not None else None
    if ":" in t:
        kind, key = t.split(":", 1)
        if not kind.strip() or not key.strip():
            return None
        return t
    return _normalize_rel_intent_path(t)


def _parse_intents(raw_list):
    """Parse repeatable/comma-separated `--intents 'path_or_symbol:op,...'`."""
    if not raw_list:
        return []
    parsed = []
    seen = set()
    for chunk in raw_list:
        if chunk is None or not str(chunk).strip():
            raise ValueError("empty --intents value")
        for item in str(chunk).split(","):
            part = item.strip()
            if not part:
                raise ValueError(f"empty item in --intents {chunk!r}")
            if "=" in part and ":" in part.split("=", 1)[0]:
                lhs, op = part.rsplit("=", 1)
            elif ":" in part:
                lhs, op = part.rsplit(":", 1)
            else:
                raise ValueError(f"invalid --intents item {part!r}: expected TARGET:OP")
            op = op.strip()
            if op not in ADDITIVE and op not in DESTRUCTIVE:
                raise ValueError(
                    f"invalid --intents operation {op!r} in {part!r}: must be one of {sorted(ADDITIVE | DESTRUCTIVE)}"
                )
            target = _normalize_intent_target(lhs)
            if target is None:
                raise ValueError(f"invalid --intents target {lhs!r}")
            key = (target, op)
            if key not in seen:
                seen.add(key)
                parsed.append({"target": target, "operation": op})
    return parsed


def _extract_path_core(target):
    if target.startswith("path:"):
        return _normalize_rel_intent_path(target[5:])
    if ":" in target:
        return None
    return _normalize_rel_intent_path(target)


def _targets_overlap(t_a, t_b):
    if t_a == t_b:
        return True
    p_a = _extract_path_core(t_a)
    p_b = _extract_path_core(t_b)
    if p_a and p_b:
        if p_a == p_b or p_a.startswith(p_b + "/") or p_b.startswith(p_a + "/"):
            return True
    return False


def _ops_collide(op_a, op_b):
    if (op_a in ADDITIVE) != (op_b in ADDITIVE):
        return True
    if op_a in DESTRUCTIVE and op_b in DESTRUCTIVE:
        return True
    if op_a in ("modify", "extend") and op_b in ("modify", "extend"):
        return True
    return False


def _record_intent_items(rec):
    items = []
    raw_intents = rec.get("intents")
    if isinstance(raw_intents, list):
        for it in raw_intents:
            if isinstance(it, dict) and isinstance(it.get("target"), str) and isinstance(it.get("operation"), str):
                items.append((it["target"], it["operation"]))
    if isinstance(rec.get("scope"), str) and isinstance(rec.get("operation"), str):
        items.append((rec["scope"], rec["operation"]))
    return items


def _find_intent_overlaps(query_intents, opened_map, exclude_task_id=None):
    hits = []
    seen_hits = set()
    for task_id, rec in sorted(opened_map.items()):
        if exclude_task_id is not None and task_id == exclude_task_id:
            continue
        other_items = _record_intent_items(rec)
        for q in query_intents:
            qt, qop = q["target"], q["operation"]
            for ot, oop in other_items:
                if _targets_overlap(qt, ot) and _ops_collide(qop, oop):
                    hkey = (task_id, qt, qop, ot, oop)
                    if hkey not in seen_hits:
                        seen_hits.add(hkey)
                        hits.append({
                            "task_id": task_id,
                            "owner": rec["owner"],
                            "query_target": qt,
                            "query_operation": qop,
                            "open_target": ot,
                            "open_operation": oop,
                        })
    return hits


def _heartbeat_dir():
    return LEDGER.parent / ".heartbeats"


def _heartbeat_path(task_id):
    return _heartbeat_dir() / f"{task_id}.heartbeat"


def _remove_heartbeat_if_present(task_id):
    hb_dir = _heartbeat_dir()
    try:
        st_dir = os.lstat(str(hb_dir))
    except OSError:
        return
    if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
        return
    hb = hb_dir / f"{task_id}.heartbeat"
    try:
        os.lstat(str(hb))
        os.unlink(str(hb))
    except OSError:
        pass


def _write_heartbeat(task_id, owner):
    parent = LEDGER.parent
    parent.mkdir(parents=True, exist_ok=True)
    if os.path.islink(str(parent)):
        pass  # valid ancestor symlink to directory is allowed (consistent with claims.jsonl)
    hb_dir = _heartbeat_dir()
    if hb_dir.exists() or hb_dir.is_symlink():
        st_d = os.lstat(str(hb_dir))
        if stat.S_ISLNK(st_d.st_mode) or not stat.S_ISDIR(st_d.st_mode):
            sys.exit(f"refusing symlinked or non-directory heartbeat store: {hb_dir}")
    else:
        hb_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    hb_file = _heartbeat_path(task_id)
    try:
        st_f = os.lstat(str(hb_file))
        if stat.S_ISLNK(st_f.st_mode) or not stat.S_ISREG(st_f.st_mode):
            sys.exit(f"refusing non-regular heartbeat sidecar: {hb_file}")
    except FileNotFoundError:
        pass
    now_epoch = int(time.time())
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now_epoch))
    payload = json.dumps({"task_id": task_id, "owner": owner, "ts": now_iso, "epoch": now_epoch}) + "\n"
    fd, tmp_p = tempfile.mkstemp(dir=str(hb_dir), prefix=f".{task_id}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_p, str(hb_file))
    except Exception:
        try:
            os.unlink(tmp_p)
        except OSError:
            pass
        raise
    return now_iso, now_epoch


def _parse_claim_ts_epoch(ts_str):
    if not isinstance(ts_str, str) or not ts_str:
        return None
    try:
        return int(time.mktime(time.strptime(ts_str, "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, OverflowError):
        return None


def _read_heartbeat_info(task_id, expected_owner, claim_epoch):
    hb_dir = _heartbeat_dir()
    try:
        st_d = os.lstat(str(hb_dir))
        if stat.S_ISLNK(st_d.st_mode) or not stat.S_ISDIR(st_d.st_mode):
            return None
        hb_file = _heartbeat_path(task_id)
        st_f = os.lstat(str(hb_file))
        if not stat.S_ISREG(st_f.st_mode) or st_f.st_size > 16384:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(hb_file), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            obj = json.loads(fh.read())
        if not isinstance(obj, dict):
            return None
        if obj.get("task_id") != task_id or obj.get("owner") != expected_owner:
            return None
        ep = obj.get("epoch")
        if type(ep) is not int:
            return None
        if claim_epoch is not None and ep < claim_epoch:
            return None
        return {"epoch": ep, "ts": obj.get("ts") if isinstance(obj.get("ts"), str) else time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ep))}
    except Exception:
        return None


def _hidden_by_broken_ancestor():
    """Return the offending path if the (lstat-missing) ledger is absent only because an ancestor component
    is a dangling/looping symlink -- history could hide behind it, so absence must not be believed. A VALID
    ordinary ancestor symlink (e.g. /tmp -> /private/tmp) and cleanly missing directories return None.
    ENOTDIR / other lstat errors propagate as OSError (caller treats as UNKNOWN)."""
    import stat
    cur = os.path.join(os.getcwd(), str(LEDGER)) if not os.path.isabs(str(LEDGER)) else str(LEDGER)
    while True:
        try:
            mode = os.lstat(cur).st_mode
        except FileNotFoundError:
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                return None
            cur = parent
            continue
        if stat.S_ISLNK(mode) and not os.path.exists(cur):
            return cur
        return None  # first existing, resolvable ancestor: everything below it is cleanly absent


def _recs():
    # tolerant parse: skip malformed/incomplete lines but COUNT them (same discipline as hold.py), so
    # `status` warns instead of a partial write silently hiding an open claim.
    global _BAD
    _BAD = 0
    recs = []
    team = _strict()
    if team:
        import stat
        try:
            mode = LEDGER.lstat().st_mode
        except FileNotFoundError:
            try:
                broken = _hidden_by_broken_ancestor()
            except OSError as e:
                _unknown(f"cannot inspect ancestors of {LEDGER}: {e}")
            if broken is not None:
                _unknown(f"{LEDGER} sits under a broken symlink ({broken}); history may be hidden")
            return recs
        except OSError as e:
            _unknown(f"cannot inspect {LEDGER}: {e}")
        if not stat.S_ISREG(mode):
            _unknown(f"{LEDGER} is not a regular file")
    elif not LEDGER.exists():
        return recs
    try:
        text = LEDGER.read_text(encoding="utf-8", errors="strict" if team else "replace")
    except (OSError, UnicodeError) as e:
        _unknown(f"cannot read {LEDGER}: {e}")
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            o = json.loads(line)
        except ValueError:
            _BAD += 1; continue
        ev = o.get("ev") if isinstance(o, dict) else None
        valid = (isinstance(o, dict) and ev in ("claimed", "released", "stolen")
                 and isinstance(o.get("task_id"), str) and isinstance(o.get("owner"), str))
        if valid and ev in ("claimed", "stolen"):
            # A tokenless (or non-token-shaped) claimed/stolen record can never be released -- no real
            # CLI can supply a --token that equals a missing field OR an un-argv-able value like an
            # embedded NUL byte -- it would permanently wedge that task-id open except through --steal.
            # Treat it as malformed/incomplete, exactly like any other broken line, instead of a valid
            # open claim. Require the EXACT secrets.token_hex(16) shape, not just "non-empty string".
            token = o.get("token")
            valid = isinstance(token, str) and bool(_TOKEN_RE.match(token))
        if valid:
            recs.append(o)
        else:
            _BAD += 1
    if team and _BAD:
        _unknown(f"has {_BAD} malformed line(s) in {LEDGER}")
    return recs


def _append(rec):
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a") as f:
        f.write(json.dumps(rec) + "\n")


@contextlib.contextmanager
def _ledger_lock():
    # Same fcntl idiom as hold.py's _ledger_lock(): serialize concurrent mutations (the read-check-append
    # in claim/release/steal) with an exclusive OS lock on a sibling .lock file.
    if fcntl is None:
        yield; return
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with open(str(LEDGER) + ".lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def open_claims(recs=None):
    """Fold the ledger to {task_id: currently-open claim record}. This is THE ONE fold primitive that
    both `status` and `steal` use -- steal re-folds fresh, inside the lock, immediately before deciding,
    never trusting an earlier separately-fetched status call (closes the TOCTOU class the committee flagged)."""
    from_disk = recs is None
    recs = _recs() if from_disk else recs
    strict = from_disk and _strict()
    open_by_task = {}
    for r in recs:
        current = open_by_task.get(r["task_id"])
        if strict:
            if not _valid_task_id(r["task_id"]) or not r["owner"].strip():
                _unknown("contains an invalid task/owner")
            if r["ev"] == "claimed" and current is not None:
                _unknown(f"contains conflicting claims for {r['task_id']}")
            if r["ev"] == "stolen" and not (isinstance(r.get("reason"), str) and r["reason"].strip()):
                _unknown("contains a steal without a human reason")
            if r["ev"] == "stolen":
                # provenance must match the fold: previous_owner is the EXACT current owner when a claim is
                # open, and absent when none is. Missing/wrong/spurious predecessor is contradictory.
                if current is not None:
                    if r.get("previous_owner") != current["owner"]:
                        _unknown(f"contains a steal of {r['task_id']} whose previous_owner does not match "
                                 f"the actual current owner")
                elif "previous_owner" in r:
                    _unknown(f"contains a steal of {r['task_id']} naming a previous_owner but no claim was open")
            if r["ev"] == "released" and (current is None or current["owner"] != r["owner"]):
                _unknown(f"contains a contradictory release for {r['task_id']}")
        if r["ev"] in ("claimed", "stolen"):
            open_by_task[r["task_id"]] = r
        elif r["ev"] == "released":
            open_by_task.pop(r["task_id"], None)
    return open_by_task


def _run(argv):
    # selfcheck helper: invoke the REAL main() (real argparse, real claim/release/steal/status code
    # paths, real _ledger_lock/_recs/_append/open_claims) and capture the result, instead of
    # reimplementing any of this script's own logic.
    global _FORCE_STRICT
    orig_strict = _FORCE_STRICT
    out = io.StringIO()
    code = 0
    exc = None
    try:
        with contextlib.redirect_stdout(out):
            main(argv)
    except SystemExit as e:
        code = 1
        exc = e.code
    finally:
        _FORCE_STRICT = orig_strict
    return code, out.getvalue().strip(), exc


def _token_from_output(out):
    # both claim's and steal's success message end in 'token=<hex>' -- pull it out for a subsequent
    # release call, exactly as a real caller would have to save it from the CLI's own printed output.
    for tok in out.split():
        if tok.startswith("token="):
            return tok[len("token="):]
    return None


def _selfcheck_live():
    # Runs the *actual* CLI paths (main -> claim/release/steal/status) against a scratch ledger in a
    # temp dir, so this selfcheck would fail if the real ownership check / TOCTOU-safe steal fold /
    # task-id validation were ever broken -- not a parallel reimplementation of that logic.
    global LEDGER, _LEDGER_FALLBACK
    orig_ledger = LEDGER
    orig_fallback = _LEDGER_FALLBACK
    tmpdir = tempfile.mkdtemp(prefix="claim-ledger-selfcheck-")
    LEDGER = pathlib.Path(tmpdir) / "claims.jsonl"
    _LEDGER_FALLBACK = False
    try:
        # basic claim -> visible in status -> release -> gone from status.
        code, out, _ = _run(["claim", "--task-id", "t1", "--owner", "agent-a"])
        assert code == 0, "first claim on an unclaimed task-id should succeed"
        tok_a = _token_from_output(out)
        assert tok_a, "claim must print a token the caller can later use to release"
        code, out, _ = _run(["status"])
        assert code == 0 and "t1" in out and "agent-a" in out, "status must show the open claim"
        assert tok_a not in out, "status must NEVER print the claim token"

        # collision: a different owner claiming an already-open task-id must fail, and append nothing.
        pre_len = len(_recs())
        code, _, exc = _run(["claim", "--task-id", "t1", "--owner", "agent-b"])
        assert code != 0, "claiming an already-open task-id must fail"
        assert len(_recs()) == pre_len, "a rejected claim must not append any record"

        # settled decision #3: claim is NOT idempotent, even for the SAME owner re-claiming.
        code, _, exc = _run(["claim", "--task-id", "t1", "--owner", "agent-a"])
        assert code != 0, "re-claiming an already-open task-id must fail even for the same owner"

        # ownership check on release: a different owner's release must be rejected (IDOR-style guard),
        # even if they happen to supply SOME token (they can't know the real one).
        pre_len = len(_recs())
        code, _, exc = _run(["release", "--task-id", "t1", "--owner", "agent-b", "--token", "guessed-or-irrelevant"])
        assert code != 0, "release by a non-owning owner must be rejected"
        assert "agent-b" not in str(exc) or "agent-a" in str(exc), "rejection should name the real owner"
        assert len(_recs()) == pre_len, "a rejected release must not append any record"
        assert "t1" in open_claims(), "claim must stay open after a rejected release"

        # token check on release: the CORRECT --owner with a WRONG (or missing) --token must be
        # rejected exactly like a wrong-owner attempt -- a repeated/guessed owner label alone must not
        # be enough to release someone else's claim.
        pre_len = len(_recs())
        code, _, exc = _run(["release", "--task-id", "t1", "--owner", "agent-a", "--token", "not-the-real-token"])
        assert code != 0, "release with the right owner but the WRONG token must be rejected"
        assert len(_recs()) == pre_len, "a token-mismatched release must not append any record"
        assert "t1" in open_claims(), "claim must stay open after a token-mismatched release"
        assert tok_a not in str(exc), "the rejection must not leak the real token"

        # release by the true owner WITH the correct token succeeds, and the task-id becomes claimable
        # again.
        code, _, _ = _run(["release", "--task-id", "t1", "--owner", "agent-a", "--token", tok_a])
        assert code == 0, "release by the true owner with the correct token must succeed"
        assert "t1" not in open_claims(), "released task-id must not show as open"
        code, out, _ = _run(["claim", "--task-id", "t1", "--owner", "agent-c"])
        assert code == 0, "a released task-id must be claimable again by anyone"
        tok_c = _token_from_output(out)

        # release with no open claim at all must fail cleanly.
        code, _, _ = _run(["release", "--task-id", "t1", "--owner", "agent-c", "--token", tok_c])
        assert code == 0
        code, _, _ = _run(["release", "--task-id", "t1", "--owner", "agent-c", "--token", tok_c])
        assert code != 0, "releasing a task-id with no open claim must fail"

        # steal requires a non-empty --reason.
        code, _, exc = _run(["steal", "--task-id", "t1", "--owner", "agent-d", "--reason", "   "])
        assert code != 0, "steal with a blank --reason must be rejected"

        # steal on a task-id with NO current open claim still works, and its event type is 'stolen'
        # (distinct from 'claimed'), for an honest audit trail.
        code, _, _ = _run(["steal", "--task-id", "t1", "--owner", "agent-d", "--reason", "human override, agent-c stalled"])
        assert code == 0
        stolen_recs = [r for r in _recs() if r["ev"] == "stolen" and r["task_id"] == "t1"]
        assert stolen_recs and stolen_recs[-1]["owner"] == "agent-d", "steal must record a distinct 'stolen' event"
        assert "reason" in stolen_recs[-1] and stolen_recs[-1]["reason"].strip(), "stolen record must carry the reason"

        # steal unconditionally closes whatever was open (even mid-claim by yet another owner) and
        # reopens under the new owner.
        code, _, _ = _run(["claim", "--task-id", "t2", "--owner", "agent-e"])
        assert code == 0
        code, _, _ = _run(["steal", "--task-id", "t2", "--owner", "agent-f", "--reason", "reclaim stalled task"])
        assert code == 0
        opened = open_claims()
        assert opened["t2"]["owner"] == "agent-f", "steal must reopen the task-id under the new owner"

        # scope/operation: claim --scope renders as scope=... op=... in status; conflicts against an
        # opposite-class operation on the SAME scope exits 1 and reports it; a same-class (additive)
        # operation on the same scope, or any operation on a DIFFERENT scope, exits 0 and is silent; a
        # claim made with no --scope at all is invisible to every conflicts query.
        code, _, _ = _run(["claim", "--task-id", "scoped1", "--owner", "agent-s", "--scope", "symbol:X=add"])
        assert code == 0, "claim with --scope must succeed"
        code, out, _ = _run(["status"])
        assert "scope=symbol:X op=add" in out, "status must render scope/operation when present"

        code, out, exc = _run(["conflicts", "--scope", "symbol:X=remove"])
        assert exc == 1, "an opposite-class (destructive vs. additive) operation on the same scope must exit 1"
        assert '"task_id": "scoped1"' in out and '"operation": "add"' in out, (
            "conflicts must report the conflicting claim as a JSON line")

        code, out, exc = _run(["conflicts", "--scope", "symbol:X=extend"])
        assert exc == 0 and out == "", "a same-class (additive) operation on the same scope must exit 0, silent"

        code, out, exc = _run(["conflicts", "--scope", "other:Y=remove"])
        assert exc == 0 and out == "", "a different scope must never conflict"

        code, _, _ = _run(["claim", "--task-id", "unscoped1", "--owner", "agent-u"])
        assert code == 0, "claim with no --scope at all must still succeed"
        code, out, _ = _run(["status"])
        assert "scope=" not in out.split("[unscoped1]")[1].split("\n")[0], (
            "status must omit scope/op entirely for a claim with no declared scope")
        code, out, exc = _run(["conflicts", "--scope", "symbol:X=remove"])
        assert '"task_id": "unscoped1"' not in out, (
            "a claim with no declared scope must be invisible to every conflicts query, never reported")

        # steal never carries forward scope/operation automatically -- the new claim starts unscoped
        # unless the stealer supplies its own fresh --scope on the same steal call.
        code, _, _ = _run(["claim", "--task-id", "stealscope", "--owner", "agent-g",
                            "--scope", "symbol:Z=replace"])
        assert code == 0
        code, _, _ = _run(["steal", "--task-id", "stealscope", "--owner", "agent-h",
                            "--reason", "no scope carryover check"])
        assert code == 0
        assert "scope" not in open_claims()["stealscope"], (
            "steal without its own --scope must not carry forward the stolen claim's scope")
        code, out, exc = _run(["conflicts", "--scope", "symbol:Z=remove"])
        assert exc == 0 and out == "", (
            "a stolen claim with no fresh --scope must not conflict via the old (dropped) scope")

        # invalid --scope shapes (missing operation, missing colon, unknown operation) must be rejected.
        for bad_scope in ("symbol:X", "symbolX=add", "symbol:X=frobnicate", "symbol:X="):
            code, _, _ = _run(["claim", "--task-id", "badscope", "--owner", "agent-b",
                                "--scope", bad_scope])
            assert code != 0, f"invalid --scope {bad_scope!r} must be rejected"

        # regression: scope's KIND:KEY portion is free text like --owner -- no new sanitization beyond
        # what json.dumps already provides, so whitespace inside it must NOT be rejected.
        code, out, _ = _run(["claim", "--task-id", "white", "--owner", "a",
                              "--scope", "symbol:Has Space=add"])
        assert code == 0, "a --scope value with whitespace in KIND:KEY must be accepted, not rejected"
        assert open_claims()["white"]["scope"] == "symbol:Has Space", (
            "the whitespace-containing scope must be stored verbatim")
        code, out, _ = _run(["status"])
        assert "scope=symbol:Has Space op=add" in out, (
            "status must render a whitespace-containing scope verbatim")
        code, out, exc = _run(["conflicts", "--scope", "symbol:Has Space=remove"])
        assert exc == 1, "conflicts must exact-match a whitespace-containing scope"

        # TOCTOU guard, forced via a GENUINE concurrent race (not a pre-written ledger line the steal
        # call then just reads normally -- that proves nothing, since nothing else is running while it
        # reads). A background thread performs a full COMPETING steal on the same task-id, released the
        # instant our own fold call returns, so its window to run lands exactly in the gap between our
        # fold and our lock acquisition -- the real defect being guarded against. If steal ever folds
        # BEFORE acquiring the lock again, the competitor can complete during that gap and our own
        # recorded previous_owner will be stale; if steal folds INSIDE the lock (the fix), the
        # competitor blocks on the same fcntl lock and cannot run until we're done.
        import threading
        _append({"ev": "claimed", "task_id": "race", "owner": "agent-a", "token": secrets.token_hex(16),
                 "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})
        real_open_claims = open_claims
        race_started = threading.Event()

        def _slow_open_claims(recs=None):
            result = real_open_claims(recs)
            if "race" in result and not race_started.is_set():
                race_started.set()  # let the competitor go, then hold this result open for a window
                time.sleep(0.3)
            return result

        def _competitor():
            race_started.wait(timeout=2)
            # NOTE: deliberately NOT wrapped in contextlib.redirect_stdout here -- that context manager
            # mutates a single global (sys.stdout) via save/restore, which is not safe to enter/exit
            # concurrently from two threads at once (it can leave sys.stdout pointing at a stale,
            # already-thrown-away StringIO after both threads finish). A little print noise on real
            # stdout during selfcheck is harmless; a silently corrupted sys.stdout is not.
            main(["steal", "--task-id", "race", "--owner", "concurrent-winner", "--reason", "racing steal"])

        t = threading.Thread(target=_competitor)
        t.start()
        globals()["open_claims"] = _slow_open_claims
        try:
            code, _, _ = _run(["steal", "--task-id", "race", "--owner", "victim-thief", "--reason", "toctou race"])
        finally:
            globals()["open_claims"] = real_open_claims
        t.join(timeout=5)
        assert not t.is_alive(), "competitor steal thread never finished -- test setup broken"
        assert code == 0

        # Ledger append order under the fcntl lock IS the true chronological order (ts has only
        # 1-second resolution, so it can't be trusted to order these two). Every 'stolen' record's
        # previous_owner must match the owner of whichever record truly precedes it in ledger order.
        race_recs = [r for r in _recs() if r["task_id"] == "race" and r["ev"] in ("claimed", "stolen")]
        assert len(race_recs) == 3, "expected exactly claimed + 2 stolen records for 'race'"
        for i in range(1, len(race_recs)):
            if race_recs[i]["ev"] == "stolen" and "previous_owner" in race_recs[i]:
                assert race_recs[i]["previous_owner"] == race_recs[i - 1]["owner"], (
                    f"stolen record claims previous_owner={race_recs[i]['previous_owner']!r} but the ledger's "
                    f"true immediately-preceding owner was {race_recs[i - 1]['owner']!r} -- steal must fold "
                    f"the ledger fresh INSIDE the lock, not from a stale pre-lock snapshot")

        # task-id validation: empty, path separators, null bytes, bad chars, embedded newline (Bug C:
        # regex '$' matches just before a trailing \n, not only true end-of-string), and over-length
        # must all fail.
        for bad in ("", "../etc", "a/b", "a\0b", "bad id", "*", "a" * 129, "ok\n"):
            code, _, _ = _run(["claim", "--task-id", bad, "--owner", "agent-x"])
            assert code != 0, f"invalid task-id {bad!r} must be rejected"

        # status must warn (not silently hide) when the ledger has malformed lines.
        with LEDGER.open("a") as f:
            f.write("not json at all\n")
        code, out, _ = _run(["status"])
        assert code == 0 and "malformed" in out.lower(), "status must surface malformed-line corruption"

        # Bug B regression: a tokenless 'claimed' record (e.g. a leftover/malformed/hand-edited ledger
        # line predating the token requirement) must be treated as malformed/incomplete -- NOT as a
        # valid open claim, since no caller could ever supply a token equal to a missing field, which
        # would permanently wedge the task-id except through --steal.
        bad_before = _BAD
        with LEDGER.open("a") as f:
            f.write(json.dumps({"ev": "claimed", "task_id": "tokenless", "owner": "agent-z",
                                 "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}) + "\n")
        assert "tokenless" not in open_claims(), "a tokenless claimed record must NOT fold into an open claim"
        code, out, _ = _run(["status"])
        assert code == 0 and "tokenless" not in out, "status must not show a tokenless record as open"
        _recs()  # refresh _BAD as a side effect
        assert _BAD > bad_before, "a tokenless claimed record must be counted as malformed (_BAD)"
        code, out, _ = _run(["claim", "--task-id", "tokenless", "--owner", "agent-fresh"])
        assert code == 0, "the task-id must be immediately claimable fresh, not wedged by the tokenless record"

        # Round-5 Bug B regression: a NUL-byte token IS a non-empty string, so the old "non-empty
        # string" check would have wrongly accepted it -- but no real CLI can ever supply a --token
        # argv value containing an embedded NUL byte, so a record carrying one is just as permanently
        # unwedgeable as a missing token. It must be rejected by the exact secrets.token_hex(16) shape
        # check, not just truthiness.
        bad_before = _BAD
        with LEDGER.open("a") as f:
            f.write(json.dumps({"ev": "claimed", "task_id": "nultoken", "owner": "agent-z",
                                 "token": "\u0000", "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}) + "\n")
        assert "nultoken" not in open_claims(), "a NUL-byte-token claimed record must NOT fold into an open claim"
        code, out, _ = _run(["status"])
        assert code == 0 and "nultoken" not in out, "status must not show a NUL-byte-token record as open"
        _recs()  # refresh _BAD as a side effect
        assert _BAD > bad_before, "a NUL-byte-token claimed record must be counted as malformed (_BAD)"
        code, out, _ = _run(["claim", "--task-id", "nultoken", "--owner", "agent-fresh"])
        assert code == 0, "the task-id must be immediately claimable fresh, not wedged by the NUL-byte-token record"

        # real concurrency: N threads racing to claim the SAME task-id simultaneously must yield exactly
        # one winner, and the ledger must end up with exactly one 'claimed' record for it -- proves the
        # fcntl lock (and folding inside it) actually serializes the read-check-append, not just in theory.
        results = []
        barrier = threading.Barrier(8)

        def _attempt(i):
            barrier.wait()
            try:
                main(["claim", "--task-id", "conc", "--owner", f"agent-{i}"])
                results.append(True)
            except SystemExit:
                results.append(False)

        threads = [threading.Thread(target=_attempt, args=(i,)) for i in range(8)]
        with contextlib.redirect_stdout(io.StringIO()):
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert results.count(True) == 1, "exactly one concurrent claim on the same task-id must win"
        claimed_for_conc = [r for r in _recs() if r["ev"] == "claimed" and r["task_id"] == "conc"]
        assert len(claimed_for_conc) == 1, "the lock must prevent more than one 'claimed' record for the same task-id"

        # --intents advisory overlap on claim/steal + conflicts --intents + heartbeat + read-only reap
        # First verify reap --json refuses the deliberately corrupted ledger above with exit 3 (UNKNOWN):
        _, _, exc_corrupt = _run(["reap", "--stale-after", "30m", "--json"])
        assert exc_corrupt == 3, f"reap --json must exit 3 on corrupt ledger, got {exc_corrupt}"

        LEDGER = pathlib.Path(tmpdir) / "clean-wave3.jsonl"
        err_buf = io.StringIO()
        code, out_i1, _ = _run(["claim", "--task-id", "intent-1", "--owner", "sup-1",
                                "--intents", "bin/plan-committee.sh:modify, skills/secondmate:extend"])
        assert code == 0 and "token=" in out_i1
        tok_i1 = _token_from_output(out_i1)
        with contextlib.redirect_stderr(err_buf):
            code, out_i2, _ = _run(["claim", "--task-id", "intent-2", "--owner", "sup-2",
                                    "--intents", "skills/secondmate/SKILL.md:modify"])
        assert code == 0 and "token=" in out_i2, "advisory --intents overlap must still exit 0 and emit token="
        assert "WARNING: advisory intent collision" in err_buf.getvalue(), "expected stderr advisory warning"

        code, out_cf, exc_cf = _run(["conflicts", "--intents", "bin/plan-committee.sh:replace"])
        assert exc_cf == 1 and '"task_id": "intent-1"' in out_cf, "conflicts --intents must exit 1 on collision"

        # heartbeat + read-only reap --stale-after
        code, out_hb, _ = _run(["heartbeat", "--task-id", "intent-1", "--owner", "sup-1", "--token", tok_i1])
        assert code == 0 and "heartbeat" in out_hb
        # Append an older open claim (2 hours ago) and verify reap reports ONLY that stale claim without modifying ledger!
        old_ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(int(time.time()) - 7200))
        _append({"ev": "claimed", "task_id": "intent-old", "owner": "sup-old",
                 "token": secrets.token_hex(16), "ts": old_ts})
        ledger_bytes_before_reap = LEDGER.read_bytes()
        code, out_reap, exc_reap = _run(["reap", "--stale-after", "30m", "--json"])
        assert exc_reap == 1, f"expected reap exit 1 on stale claim, got {exc_reap}"
        reap_doc = json.loads(out_reap)
        stale_ids = {c["task_id"] for c in reap_doc["stale_claims"]}
        assert "intent-old" in stale_ids and "intent-1" not in stale_ids, f"unexpected stale set: {stale_ids}"
        assert tok_i1 not in out_reap, "reap must never leak claim tokens"
        assert LEDGER.read_bytes() == ledger_bytes_before_reap, "reap must be 100% read-only on claims.jsonl"
        assert "intent-old" in open_claims(), "reap must never auto-release stale claims"

        # release cleans up heartbeat sidecar
        code, _, _ = _run(["release", "--task-id", "intent-1", "--owner", "sup-1", "--token", tok_i1])
        assert code == 0 and not _heartbeat_path("intent-1").exists(), "release must remove heartbeat sidecar"
    finally:
        LEDGER = orig_ledger
        _LEDGER_FALLBACK = orig_fallback
        shutil.rmtree(tmpdir, ignore_errors=True)


def _selfcheck_default_ledger_path():
    # Bug A regression test: with SM_CLAIM_LEDGER and SM_LOOP_STATE both unset, two claim-ledger.py
    # invocations from DIFFERENT CWDs inside the SAME git repo (the primary checkout + a linked
    # worktree) must resolve to the IDENTICAL default ledger file -- otherwise two sub-agent-supervisors,
    # each in their own worktree (the normal herdr setup), could each 'succeed' at claiming the same
    # task-id in blissful ignorance of each other. Only a real subprocess per CWD can test this
    # faithfully -- a frozen in-process global can't model 'a different process started elsewhere'.
    tmp = tempfile.mkdtemp(prefix="claim-ledger-pathcheck-")
    try:
        repo = os.path.join(tmp, "repo")
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        subprocess.run(["git", "-C", repo, "config", "user.email", "a@a"], check=True)
        subprocess.run(["git", "-C", repo, "config", "user.name", "a"], check=True)
        with open(os.path.join(repo, "f"), "w") as f:
            f.write("x")
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "init"], check=True)
        wt = os.path.join(tmp, "wt")
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "-b", "feat", wt, "main"], check=True)

        env = {k: v for k, v in os.environ.items() if k not in ("SM_CLAIM_LEDGER", "SM_LOOP_STATE")}

        def _cli(cwd, argv):
            return subprocess.run([sys.executable, _SCRIPT_PATH] + argv, cwd=cwd, env=env,
                                   capture_output=True, text=True)

        p1 = _cli(repo, ["claim", "--task-id", "shared-task", "--owner", "supervisor-a"])
        assert p1.returncode == 0, f"claim from the primary checkout should succeed: {p1.stderr}"
        p2 = _cli(wt, ["claim", "--task-id", "shared-task", "--owner", "supervisor-b"])
        assert p2.returncode != 0, (
            "claim from a DIFFERENT worktree of the SAME repo, same task-id, must be rejected -- if it "
            "succeeds, the two CWDs resolved to two different (unshared) default ledger files")

        common_dir = subprocess.run(["git", "-C", repo, "rev-parse", "--git-common-dir"],
                                     capture_output=True, text=True, check=True).stdout.strip()
        common_dir_path = pathlib.Path(common_dir)
        if not common_dir_path.is_absolute():
            common_dir_path = pathlib.Path(repo) / common_dir_path
        expected = common_dir_path.resolve().parent / ".secondmate" / "claims.jsonl"
        assert expected.exists(), f"expected the shared default ledger to land at {expected}"
        recs = [json.loads(line) for line in expected.read_text().splitlines() if line.strip()]
        assert any(r.get("task_id") == "shared-task" and r.get("owner") == "supervisor-a" for r in recs), (
            "the shared default ledger did not record the expected claim")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _selfcheck_no_git_fallback_warns():
    # Outside any git repo (SM_CLAIM_LEDGER/SM_LOOP_STATE both unset), the CWD-relative fallback must
    # still work, but must warn loudly on stderr -- never silently succeed with an unshared ledger.
    tmp = tempfile.mkdtemp(prefix="claim-ledger-nogit-")
    try:
        env = {k: v for k, v in os.environ.items() if k not in ("SM_CLAIM_LEDGER", "SM_LOOP_STATE")}
        p = subprocess.run([sys.executable, _SCRIPT_PATH, "claim", "--task-id", "t", "--owner", "a"],
                            cwd=tmp, env=env, capture_output=True, text=True)
        assert p.returncode == 0, f"claim outside a git repo should still work via the fallback: {p.stderr}"
        assert "WARNING" in p.stderr and "git" in p.stderr.lower(), (
            "the no-git fallback must warn loudly on stderr, not silently succeed")
        assert (pathlib.Path(tmp) / ".secondmate" / "claims.jsonl").exists(), (
            "fallback ledger should land at ./.secondmate/claims.jsonl relative to the CWD")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _selfcheck_bare_repos_dont_collide():
    # Bug A regression: for a BARE repo, `git rev-parse --git-common-dir` returns '.' (the bare repo IS
    # its own common-dir) -- taking its PARENT (as the non-bare case correctly does) lands OUTSIDE the
    # bare repo entirely, in whatever directory happens to contain it, colliding with any unrelated
    # sibling bare repo placed nearby (same collision class as a submodule's git-dir under a
    # superproject's .git/modules/). Two independent bare repos under the same parent directory must
    # resolve to two DIFFERENT default ledgers.
    tmp = tempfile.mkdtemp(prefix="claim-ledger-barecheck-")
    try:
        bare1 = os.path.join(tmp, "repo1.git")
        bare2 = os.path.join(tmp, "repo2.git")
        subprocess.run(["git", "init", "-q", "--bare", bare1], check=True)
        subprocess.run(["git", "init", "-q", "--bare", bare2], check=True)

        env = {k: v for k, v in os.environ.items() if k not in ("SM_CLAIM_LEDGER", "SM_LOOP_STATE")}

        def _cli(cwd, argv):
            return subprocess.run([sys.executable, _SCRIPT_PATH] + argv, cwd=cwd, env=env,
                                   capture_output=True, text=True)

        p1 = _cli(bare1, ["claim", "--task-id", "bare-task", "--owner", "supervisor-a"])
        assert p1.returncode == 0, f"claim inside bare repo 1 should succeed: {p1.stderr}"
        p2 = _cli(bare2, ["claim", "--task-id", "bare-task", "--owner", "supervisor-b"])
        assert p2.returncode == 0, (
            "claim inside an UNRELATED bare repo, same task-id, must succeed independently -- if it's "
            f"rejected, the two bare repos collided on the same default ledger: {p2.stderr}")

        ledger1 = pathlib.Path(bare1) / ".secondmate" / "claims.jsonl"
        ledger2 = pathlib.Path(bare2) / ".secondmate" / "claims.jsonl"
        assert ledger1.exists(), f"expected bare repo 1's default ledger at {ledger1}"
        assert ledger2.exists(), f"expected bare repo 2's default ledger at {ledger2}"
        assert ledger1.resolve() != ledger2.resolve(), "the two bare repos must NOT share a default ledger"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _selfcheck_submodules_dont_collide():
    # Round-5 Bug A regression: for a SUBMODULE, `git rev-parse --git-common-dir` resolves to something
    # like '.git/modules/<name>' -- basename is the submodule's own name, NOT '.git'. The bare-repo-only
    # special case from round 4 did not cover this: it fell through to the normal 'anchor at parent'
    # branch, and TWO DIFFERENT submodules of the same superproject ('.git/modules/one',
    # '.git/modules/two') both resolve to the SAME parent ('.git/modules/'), colliding. Two independent
    # submodules under one superproject must resolve to two DIFFERENT default ledgers.
    tmp = tempfile.mkdtemp(prefix="claim-ledger-submodulecheck-")
    try:
        lib = os.path.join(tmp, "lib")
        subprocess.run(["git", "init", "-q", "-b", "main", lib], check=True)
        subprocess.run(["git", "-C", lib, "config", "user.email", "a@a"], check=True)
        subprocess.run(["git", "-C", lib, "config", "user.name", "a"], check=True)
        with open(os.path.join(lib, "f"), "w") as f:
            f.write("x")
        subprocess.run(["git", "-C", lib, "add", "-A"], check=True)
        subprocess.run(["git", "-C", lib, "commit", "-q", "-m", "init"], check=True)

        super_repo = os.path.join(tmp, "super")
        subprocess.run(["git", "init", "-q", "-b", "main", super_repo], check=True)
        subprocess.run(["git", "-C", super_repo, "config", "user.email", "a@a"], check=True)
        subprocess.run(["git", "-C", super_repo, "config", "user.name", "a"], check=True)
        with open(os.path.join(super_repo, "g"), "w") as f:
            f.write("y")
        subprocess.run(["git", "-C", super_repo, "add", "-A"], check=True)
        subprocess.run(["git", "-C", super_repo, "commit", "-q", "-m", "init"], check=True)
        # local-path submodules need file protocol explicitly allowed (git disables it by default).
        subprocess.run(["git", "-C", super_repo, "-c", "protocol.file.allow=always",
                         "submodule", "add", "-q", lib, "sub1"], check=True)
        subprocess.run(["git", "-C", super_repo, "-c", "protocol.file.allow=always",
                         "submodule", "add", "-q", lib, "sub2"], check=True)
        subprocess.run(["git", "-C", super_repo, "commit", "-q", "-m", "add submodules"], check=True)

        sub1 = os.path.join(super_repo, "sub1")
        sub2 = os.path.join(super_repo, "sub2")
        env = {k: v for k, v in os.environ.items() if k not in ("SM_CLAIM_LEDGER", "SM_LOOP_STATE")}

        def _cli(cwd, argv):
            return subprocess.run([sys.executable, _SCRIPT_PATH] + argv, cwd=cwd, env=env,
                                   capture_output=True, text=True)

        p1 = _cli(sub1, ["claim", "--task-id", "sub-task", "--owner", "supervisor-a"])
        assert p1.returncode == 0, f"claim inside submodule 1 should succeed: {p1.stderr}"
        p2 = _cli(sub2, ["claim", "--task-id", "sub-task", "--owner", "supervisor-b"])
        assert p2.returncode == 0, (
            "claim inside an UNRELATED submodule of the same superproject, same task-id, must succeed "
            f"independently -- if it's rejected, the two submodules collided on the same default "
            f"ledger: {p2.stderr}")

        common1 = subprocess.run(["git", "-C", sub1, "rev-parse", "--git-common-dir"],
                                  capture_output=True, text=True, check=True).stdout.strip()
        common2 = subprocess.run(["git", "-C", sub2, "rev-parse", "--git-common-dir"],
                                  capture_output=True, text=True, check=True).stdout.strip()
        ledger1 = (pathlib.Path(sub1) / common1).resolve() / ".secondmate" / "claims.jsonl"
        ledger2 = (pathlib.Path(sub2) / common2).resolve() / ".secondmate" / "claims.jsonl"
        assert ledger1.exists(), f"expected submodule 1's default ledger at {ledger1}"
        assert ledger2.exists(), f"expected submodule 2's default ledger at {ledger2}"
        assert ledger1 != ledger2, "the two submodules must NOT share a default ledger"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv):
    global _FORCE_STRICT
    _FORCE_STRICT = False
    p = argparse.ArgumentParser(description="atomic task-id claims for concurrent sub-agent-supervisors")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("claim")
    c.add_argument("--task-id", required=True)
    c.add_argument("--owner", required=True)
    c.add_argument("--scope")
    c.add_argument("--intents", action="append", default=None,
                   help="optional advisory target:op list (e.g. 'bin/foo.py:modify,skills/bar:extend')")

    r = sub.add_parser("release")
    r.add_argument("--task-id", required=True)
    r.add_argument("--owner", required=True)
    r.add_argument("--token", required=True)

    s = sub.add_parser("steal")
    s.add_argument("--task-id", required=True)
    s.add_argument("--owner", required=True)
    s.add_argument("--reason", required=True)
    s.add_argument("--scope")
    s.add_argument("--intents", action="append", default=None,
                   help="optional advisory target:op list (never carried forward across steal unless specified)")

    hb = sub.add_parser("heartbeat")
    hb.add_argument("--task-id", required=True)
    hb.add_argument("--owner", default=None)
    hb.add_argument("--token", default=None)

    rp = sub.add_parser("reap")
    rp.add_argument("--stale-after", required=True, help="staleness threshold (e.g. 1800, 30m, 2h)")
    rp.add_argument("--json", action="store_true",
                    help="read-only structured output (strict history validation, never exposes tokens)")

    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true",
                    help="read-only structured output (strict history validation, never exposes tokens)")
    sub.add_parser("list")
    sub.add_parser("selfcheck")

    t = sub.add_parser("token")
    t.add_argument("--task-id", required=True)

    k = sub.add_parser("conflicts")
    k.add_argument("--scope", default=None)
    k.add_argument("--intents", action="append", default=None)
    if list(argv or ()) == ["--selfcheck"]:
        argv = ["selfcheck"]
    args = p.parse_args(argv)
    if args.cmd != "selfcheck":
        _team_mode()  # Validate even with an explicit ledger path, before any mutation.
    if (args.cmd == "status" and args.json) or args.cmd == "reap":
        _FORCE_STRICT = True
        if _LEDGER_FALLBACK:
            _unknown("cannot resolve its shared git-common-dir (set an explicit SM_CLAIM_LEDGER outside git)")

    if args.cmd in ("claim", "release", "steal", "token", "heartbeat"):
        if not _valid_task_id(args.task_id):
            sys.exit(f"invalid --task-id {args.task_id!r}: must match [A-Za-z0-9_-] and be 1-128 chars "
                      f"(no path separators, no null bytes, no empty string)")
        # before ANY lock/mkdir/write; strict history rejects blank owners, so never write one.
        # Valid owners are stored/compared exactly as given (no strip/normalization).
        if args.cmd in ("claim", "release", "steal") and not args.owner.strip():
            sys.exit("--owner must be non-blank")
        if args.cmd == "heartbeat" and args.owner is not None and not args.owner.strip():
            sys.exit("--owner must be non-blank")

    stale_after_sec = None
    if args.cmd == "reap":
        stale_after_sec = _parse_duration_seconds(args.stale_after)
        if stale_after_sec is None:
            p.error(f"invalid --stale-after {args.stale_after!r}: expected positive duration like 1800, 30m, or 2h")

    scope = operation = None
    if args.cmd in ("claim", "steal", "conflicts") and getattr(args, "scope", None) is not None:
        scope, operation = _parse_scope(args.scope)

    intents = []
    if args.cmd in ("claim", "steal", "conflicts") and getattr(args, "intents", None):
        try:
            intents = _parse_intents(args.intents)
        except ValueError as exc:
            p.error(str(exc))

    if args.cmd == "conflicts" and scope is None and not intents:
        p.error("conflicts requires --scope and/or --intents")

    if args.cmd == "claim":
        overlaps = []
        with _ledger_lock():   # read-check-append is atomic vs a concurrent claim/steal on the same task-id
            opened = open_claims()
            existing = opened.get(args.task_id)
            if existing is not None:
                sys.exit(f"task-id {args.task_id} is already claimed by {existing['owner']} "
                         f"(since {existing.get('ts', '?')}) -- release it first, or --steal with a reason")
            if intents:
                overlaps = _find_intent_overlaps(intents, opened, exclude_task_id=args.task_id)
            ts = time.strftime("%Y-%m-%dT%H:%M:%S")
            # a real, unguessable secret -- --owner alone is just a human-readable label a bug or a
            # mislabeled caller could trivially repeat; this token is the actual release-time proof.
            token = secrets.token_hex(16)
            rec = {"ev": "claimed", "task_id": args.task_id, "owner": args.owner, "token": token, "ts": ts}
            if scope is not None:
                rec["scope"] = scope
                rec["operation"] = operation
            if intents:
                rec["intents"] = intents
            _append(rec)
            _remove_heartbeat_if_present(args.task_id)
        for ov in overlaps:
            print(
                f"WARNING: advisory intent collision on {ov['query_target']} ({ov['query_operation']}) "
                f"with open claim [{ov['task_id']}] owner={ov['owner']} ({ov['open_target']}:{ov['open_operation']})",
                file=sys.stderr,
            )
        print(f"claimed {args.task_id} for {args.owner} token={token}")

    elif args.cmd == "release":
        with _ledger_lock():
            opened = open_claims()
            existing = opened.get(args.task_id)
            if existing is None:
                sys.exit(f"no open claim for task-id {args.task_id} -- nothing to release")
            if existing["owner"] != args.owner:
                sys.exit(f"task-id {args.task_id} is claimed by {existing['owner']}, not {args.owner} "
                         f"-- refusing release (use --steal with a reason if this is a deliberate override)")
            if not _tokens_match(existing.get("token"), args.token):
                sys.exit(f"task-id {args.task_id}'s claim token does not match the supplied --token -- "
                         f"refusing release (wrong or missing token; use --steal with a reason if this is a "
                         f"deliberate override)")
            ts = time.strftime("%Y-%m-%dT%H:%M:%S")
            _append({"ev": "released", "task_id": args.task_id, "owner": args.owner, "ts": ts})
            _remove_heartbeat_if_present(args.task_id)
        print(f"released {args.task_id}")

    elif args.cmd == "heartbeat":
        with _ledger_lock():
            opened = open_claims()
            existing = opened.get(args.task_id)
            if existing is None:
                sys.exit(f"no open claim for task-id {args.task_id} -- cannot record heartbeat")
            if args.owner is not None and existing["owner"] != args.owner:
                sys.exit(f"task-id {args.task_id} is claimed by {existing['owner']}, not {args.owner}")
            if args.token is not None and not _tokens_match(existing.get("token"), args.token):
                sys.exit(f"task-id {args.task_id}'s claim token does not match --token")
            hb_ts, _hb_ep = _write_heartbeat(args.task_id, existing["owner"])
        print(f"heartbeat {args.task_id} owner={existing['owner']} at={hb_ts}")

    elif args.cmd == "reap":
        opened = open_claims()
        now_ep = int(time.time())
        stale_list = []
        for task_id, r in sorted(opened.items()):
            claim_ep = _parse_claim_ts_epoch(r.get("ts"))
            hb_info = _read_heartbeat_info(task_id, r["owner"], claim_ep)
            if hb_info is not None:
                last_ep = hb_info["epoch"]
                last_ts = hb_info["ts"]
            elif claim_ep is not None:
                last_ep = claim_ep
                last_ts = r.get("ts")
            else:
                # Unparseable timestamp: surface conservatively as stale so watchdog inspects it
                last_ep = 0
                last_ts = r.get("ts")
            age = max(0, now_ep - last_ep)
            if age >= stale_after_sec:
                stale_list.append({
                    "task_id": task_id,
                    "owner": r["owner"],
                    "claimed_at": r.get("ts"),
                    "last_heartbeat_at": hb_info["ts"] if hb_info is not None else None,
                    "last_seen_at": last_ts,
                    "age_seconds": age,
                })
        if args.json:
            print(json.dumps({"stale_after_seconds": stale_after_sec, "stale_claims": stale_list}, sort_keys=True))
        else:
            if not stale_list:
                print("(no stale claims)", file=sys.stderr)
            for sc in stale_list:
                print(
                    f"[{sc['task_id']}] STALE owner={sc['owner']} age={sc['age_seconds']}s "
                    f"claimed_at={sc['claimed_at'] or '?'} last_seen={sc['last_seen_at'] or '?'} "
                    f"(advisory only; verify runtime liveness before --steal)"
                )
        sys.exit(1 if stale_list else 0)

    elif args.cmd == "token":
        # read-only: the latest open claim's release token for a task-id, so a supervisor
        # (or operator) running close-out.sh can release what spawn-sub-sup.sh claimed.
        # Same trust level as holding the token: it requires reading the repo-local ledger.
        # No lock: a torn read just yields the pre-write state, and release re-folds under lock.
        existing = open_claims().get(args.task_id)
        if existing is None:
            sys.exit(f"no open claim for task-id {args.task_id} -- nothing to token")
        print(existing["token"])

    elif args.cmd == "steal":
        if not args.reason.strip():
            sys.exit("--reason must be non-empty -- steal is a human-supervised override and the ledger "
                      "must record why the claim was reclaimed")
        overlaps = []
        with _ledger_lock():
            # Fold FRESH, inside the lock, right before deciding -- never trust an earlier snapshot.
            opened = open_claims()
            prev = opened.get(args.task_id)
            if intents:
                overlaps = _find_intent_overlaps(intents, opened, exclude_task_id=args.task_id)
            ts = time.strftime("%Y-%m-%dT%H:%M:%S")
            # steal itself needs no --token (it's the no-proof-required human-override escape hatch),
            # but the claim it OPENS is a normal new claim and needs its own fresh token too, or its new
            # owner could never `release` it through the ownership-checked path afterward.
            token = secrets.token_hex(16)
            rec = {"ev": "stolen", "task_id": args.task_id, "owner": args.owner, "token": token, "ts": ts,
                   "reason": args.reason}
            if prev is not None:
                rec["previous_owner"] = prev["owner"]
            # scope/operation and intents NEVER carried forward from `prev` -- only from this steal call's own
            # (possibly absent) flags.
            if scope is not None:
                rec["scope"] = scope
                rec["operation"] = operation
            if intents:
                rec["intents"] = intents
            _append(rec)
            _remove_heartbeat_if_present(args.task_id)
        for ov in overlaps:
            print(
                f"WARNING: advisory intent collision on {ov['query_target']} ({ov['query_operation']}) "
                f"with open claim [{ov['task_id']}] owner={ov['owner']} ({ov['open_target']}:{ov['open_operation']})",
                file=sys.stderr,
            )
        if prev is not None:
            print(f"stole {args.task_id} from {prev['owner']} for {args.owner} token={token}: {args.reason}")
        else:
            print(f"claimed (via steal, no prior open claim) {args.task_id} for {args.owner} token={token}: {args.reason}")

    elif args.cmd == "status" and args.json:
        # strict fold: any malformed/contradictory history already exited 3 (UNKNOWN) inside open_claims().
        claims = []
        for task_id, r in sorted(open_claims().items()):
            entry = {"task_id": task_id, "owner": r["owner"], "claimed_at": r.get("ts"),
                     "event": r["ev"], "scope": r.get("scope"), "operation": r.get("operation")}
            if "intents" in r:
                entry["intents"] = r["intents"]
            claims.append(entry)
        print(json.dumps({"claims": claims}, sort_keys=True))

    elif args.cmd in ("status", "list"):
        opened = open_claims()
        if not opened and _BAD == 0:
            print("(no open claims)", file=sys.stderr)  # stderr keeps stdout clean when empty
        for task_id, r in sorted(opened.items()):
            line = f"[{task_id}] owner={r['owner']} claimed_at={r.get('ts', '?')}"
            if "scope" in r and "operation" in r:  # omitted entirely for claims with no declared scope
                line += f" scope={r['scope']} op={r['operation']}"
            if isinstance(r.get("intents"), list) and r["intents"]:
                int_s = ",".join(f"{i['target']}:{i['operation']}" for i in r["intents"] if isinstance(i, dict))
                if int_s:
                    line += f" intents={int_s}"
            print(line)
        if _BAD:  # surface corruption on stdout -- never fail open
            print(f"WARNING: {_BAD} malformed line(s) in {LEDGER} -- ledger may be corrupt; reconcile manually.")

    elif args.cmd == "conflicts":
        # read-only: no lock, same lock-free precedent status/list already use for open_claims().
        opened_now = open_claims()
        hits_out = []
        if scope is not None:
            opposite = DESTRUCTIVE if operation in ADDITIVE else ADDITIVE
            for r in opened_now.values():
                if r.get("scope") == scope and r.get("operation") in opposite:
                    hits_out.append({"task_id": r["task_id"], "owner": r["owner"], "scope": r["scope"],
                                     "operation": r["operation"]})
        if intents:
            for ov in _find_intent_overlaps(intents, opened_now):
                hits_out.append({
                    "task_id": ov["task_id"],
                    "owner": ov["owner"],
                    "scope": ov["open_target"],
                    "operation": ov["open_operation"],
                    "query_target": ov["query_target"],
                    "query_operation": ov["query_operation"],
                })
        for h in hits_out:
            print(json.dumps(h))
        sys.exit(1 if hits_out else 0)

    elif args.cmd == "selfcheck":
        saved_env = {k: os.environ.get(k) for k in ("SM_TEAM_MODE", "SM_CLAIM_LEDGER", "SM_LOOP_STATE")}
        for k in saved_env:
            os.environ.pop(k, None)
        try:
            recs = [{"ev": "claimed", "task_id": "t", "owner": "a", "ts": "1"},
                     {"ev": "claimed", "task_id": "u", "owner": "b", "ts": "2"},
                     {"ev": "released", "task_id": "t", "owner": "a", "ts": "3"}]
            assert set(open_claims(recs).keys()) == {"u"}, "open-fold broken"
            recs2 = recs + [{"ev": "stolen", "task_id": "u", "owner": "c", "ts": "4", "reason": "x"}]
            assert open_claims(recs2)["u"]["owner"] == "c", "stolen event must reopen the claim under the new owner"
            assert open_claims([]) == {}, "empty ledger must fold to no open claims"
            assert _valid_task_id("sm-abc_123") and not _valid_task_id("../x") and not _valid_task_id("") \
                and not _valid_task_id("a/b") and not _valid_task_id("a" * 129), "task-id validation broken"
            assert _parse_scope("symbol:PaymentService=replace") == ("symbol:PaymentService", "replace"), (
                "--scope parsing broken")
            assert ADDITIVE.isdisjoint(DESTRUCTIVE), "additive/destructive operation classes must not overlap"
            _selfcheck_live()
            _selfcheck_default_ledger_path()
            _selfcheck_no_git_fallback_warns()
            _selfcheck_bare_repos_dont_collide()
            _selfcheck_submodules_dont_collide()
            print("ok")
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    main(sys.argv[1:])
