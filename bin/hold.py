#!/usr/bin/env python3
# ponytail: append-only JSONL ledger. Move to sqlite only if you ever get concurrent supervisor writers.
"""hold.py -- durable human-gate decisions for the maker/checker loop.

  hold.py hold --task T --q "question" [--opts "a|b|c"] [--sha SHA] -> prints new id + its provenance
                                                                        token on the next line (see
                                                                        "Provenance token" below), records
                                                                        an OPEN decision
  hold.py hold --task T --q "question" --entries-file PATH          -> a CONSOLIDATED BATCH hold: one genuine
                                                                        human decision covering several task-ids
                                                                        at once (see "Batch holds" below), instead
                                                                        of a separate --sha hold per task-id.
                                                                        Mutually exclusive with --sha (a batch
                                                                        hold's per-task-id checked-shas live in
                                                                        its own entries instead).
  hold.py answer ID --token TOK --a "the decision" [--sha SHA]      -> closes a single-task hold. TOK is this
                                                                        hold's own provenance token, shown by
                                                                        `hold`/`open`/`next` next to this exact
                                                                        hold -- required on every answer.
  hold.py answer ID --token TOK --approve "id1,id2" --reject "id3,id4"
                                                                     -> closes a BATCH hold: every task-id in the
                                                                        hold's own entries must appear in exactly
                                                                        one of --approve/--reject (structured, not
                                                                        freeform prose a caller would have to
                                                                        regex out of a decision string)
  hold.py open                                                      -> lists unanswered (RUN AT SUPERVISOR START)
  hold.py next                                                      -> prints only the single oldest open decision
  hold.py check-merge --id ID --sha SHA --task T                    -> READ-ONLY merge authorization (used by
                                                                        merge-sequencer.sh --via-pr): exit 0 only
                                                                        if hold ID exists, is ANSWERED, and is bound
                                                                        to exactly SHA (single hold: its --sha ==
                                                                        SHA; batch hold: T's entry has checked_sha
                                                                        == SHA AND T is in the answer's approved
                                                                        list). Otherwise exit 1, reason on stderr.
                                                                        Optional --repo PATH, --base REF (default main), --branch NAME. In legacy mode only, with env
SM_HOLD_DELTA_EQUIVALENCE=1, a hold
                                                                        may also stand for a LATER tip T when the held sha H is an ancestor of T, every commit since H is a
                                                                        clean merge of base or touches only audit/ or decisions.jsonl, and no file the task itself changed
                                                                        differs between H and T (any uncertainty refuses); a delta acceptance appends ONE `hold_reused` line
                                                                        to the decision ledger (the only write check-merge ever makes).
  hold.py selfcheck                                                 -> asserts the open-fold, SHA-binding, and
                                                                        provenance-token are correct

Provenance token -- REQUIRED on every `answer`: proves the answer is bound to the specific hold record
that was actually surfaced to a human (via `hold`/`open`/`next`), not just knowledge of the hold's bare
id -- anything that can read or guess an 8-char id could otherwise forge an approval today, with no
audit trail of the forgery. The token is a deterministic hash of the hold record's OWN immutable fields
already in the ledger at creation time (id, ts, task, q, and sha/batch entries when present) -- never a
random value stored only in memory or shown once, so it can always be re-derived by reading the
persisted ledger record alone (zero migration concern: `answer` can recompute the expected token for
any hold, old or new, on demand). This is NOT an identity check -- it does not prove a specific human
typed it, only that the answer is bound to the exact record that was surfaced, not a leaked/guessed id.

Ledger path: $SM_HOLD_LEDGER, else ./decisions.jsonl in the CWD (one ledger per orchestration repo).
Nothing falls through a restart: `hold.py open` reconciles from disk, never from chat memory.

--sha binds a hold (and its id) to a specific commit SHA, so a later `answer` can be checked against
the exact code state the human was shown, not silently reattached to whatever state exists when
`answer` is called. Omitting --sha on `hold` keeps old behavior exactly (no --sha required on answer).

Batch holds -- for a batch dispatcher fanning out to several concurrent sub-supervisors (see SKILL.md's
fan-out section): ONE genuine human decision per batch, not one per task-id. `--entries-file PATH` points
at a JSON file: a list of {"task_id": ..., "checked_sha": ..., "checker_verdict_path": ...}, capped at
10 entries (the same hard, non-tunable N=10 concurrent-batch cap SKILL.md's fan-out section enforces).
Each entry's own `checked_sha` is carried in the hold record exactly like today's single-task `--sha`
(this is an EXTENSION of the schema, not a replacement -- a human explicitly chose to keep the existing
1:1 task-id:checked-sha anti-reattach binding, just per-entry instead of per-hold). Every entry's
`checker_verdict_path` MUST point at a file `bin/verdict.py`'s own `read_verdict_with_envelope` accepts as
a GENUINELY valid checker envelope (its closed verdict-word enum, plus its own findings-shape/location
validation for a "fail" verdict -- reused directly, never a second, looser, parallel definition of "valid"
that a bare `{"verdict": <any string>}` dict could slip through) -- a missing path, an unreadable file, or
one verdict.py itself would call malformed/ambiguous rejects the WHOLE `hold` call (nonzero exit, no
ledger write) rather than opening a hold with a placeholder digest behind it; a human must never be able
to approve/merge an entry with no real verdict artifact behind its summary. For each entry, hold.py itself
derives a one-line digest FROM that entry's own real, verdict.py-validated envelope (never typed fresh by
whoever opens the hold, so the human's summary is provably sourced from the real verdict, never a
paraphrase) -- more than a bare pass/fail + count: the verdict word, the findings count, the distinct set
of files those findings actually flagged (a faithful blast-radius proxy -- the envelope has no explicit
"blast radius" field, but the files its own findings touch is the closest real signal it carries), and
`lens_coverage` (the closest thing the envelope has to a category/tag concept).

`answer`ing a batch hold is likewise structured, matching dispatch-report.py's own anti-prose-parsing
philosophy: `--approve`/`--reject` are each a comma-separated list of task-ids, and together they must
classify every task-id in the hold's own entries exactly once (no missing, no duplicate, no unknown
task-id) -- rejected outright otherwise, appending nothing. A rejected task-id is recorded as rejected,
never silently dropped: whoever merges only merges the approved ones (see merge-sequencer.sh/SKILL.md);
a rejected task-id's claim stays open for rework, by construction, since this script never touches
claim-ledger.py at all.
"""
import json, stat, sys, os, time, argparse, pathlib, hashlib, contextlib, io, tempfile, shutil, re, subprocess
sys.dont_write_bytecode = True
try:
    import fcntl
except ImportError:  # non-Unix (e.g. Windows) -> best-effort, no locking
    fcntl = None

LEDGER = pathlib.Path(os.environ.get("SM_HOLD_LEDGER", "decisions.jsonl"))
_BAD = 0  # count of malformed/incomplete ledger lines seen by the last _recs()

# task-id charset/length discipline mirrors claim-ledger.py's _TASK_ID_RE exactly -- a batch hold's
# entries key on the same task-ids claim-ledger.py/progress-ledger.py already validate.
_TASK_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")


def _valid_task_id(task_id):
    return isinstance(task_id, str) and bool(_TASK_ID_RE.match(task_id))


_TEAM_MODULE = None


def _team_events():
    global _TEAM_MODULE
    if _TEAM_MODULE is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "secondmate_team_events", pathlib.Path(__file__).resolve().parent / "team-events.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _TEAM_MODULE = module
    return _TEAM_MODULE


def _team():
    """True iff SM_TEAM_MODE=1; an invalid value exits (never silently legacy)."""
    try:
        return _team_events().team_mode()
    except Exception as e:
        sys.exit(f"hold: {e}")


def _valid_rec(o):
    """The one record-shape rule shared by legacy ledger lines and team-mode event files."""
    if not (isinstance(o, dict) and o.get("ev") in ("hold", "answer", "hold_reused") and isinstance(o.get("id"), str)):
        return False
    if o["ev"] == "answer":
        # a valid answer is EITHER the original single-task shape ("a" present) OR a batch-hold
        # answer ("approved"/"rejected" both present, as lists) -- an incomplete/mixed shape
        # must not close a hold (finding #1's original rationale, extended to the new shape).
        # STRICT: exactly one shape. Single: "a" (str) and neither list key. Batch: both list keys
        # (lists of valid task-id strings) and no "a". Mixed shapes never close a hold.
        if "a" in o:
            return isinstance(o["a"], str) and "approved" not in o and "rejected" not in o
        return all(isinstance(o.get(k), list) and all(_valid_task_id(t) for t in o[k])
                   for k in ("approved", "rejected"))
    if o["ev"] == "hold" and o.get("batch") is not None:
        b = o["batch"]
        if not (isinstance(b, list) and b and all(isinstance(e, dict) and _valid_task_id(e.get("task_id"))
                                                  and isinstance(e.get("checked_sha"), str)
                                                  and isinstance(e.get("digest"), str) for e in b)):
            return False
        if len({e["task_id"] for e in b}) != len(b):
            return False
    return True


def _answer_problem(hold, ans):
    """None if `ans` is a complete, well-formed answer for `hold`; else the reason. A batch hold needs a
    batch answer whose approved/rejected lists are duplicate-free, disjoint, within the batch and
    together cover every entry; a single-task hold needs a single-shape ("a") answer."""
    if hold.get("batch") is not None:
        if "a" in ans or "approved" not in ans or "rejected" not in ans:
            return "answer shape does not match batch hold"
        ap, rj = ans["approved"], ans["rejected"]
        if len(set(ap)) != len(ap) or len(set(rj)) != len(rj):
            return "duplicate task-id in answer"
        if set(ap) & set(rj):
            return "task-id both approved and rejected"
        ids = {e["task_id"] for e in hold["batch"]}
        if (set(ap) | set(rj)) != ids:
            return "answer does not classify exactly the batch's task-ids"
        return None
    if "a" not in ans or "approved" in ans or "rejected" in ans:
        return "answer shape does not match single-task hold"
    return None


def _check_answers(recs):
    """Cross-validate every answer against its hold; returns the number of violations."""
    holds = {}
    for r in recs:
        if r["ev"] == "hold":
            holds.setdefault(r["id"], r)
    bad = 0
    for r in recs:
        if r["ev"] == "answer" and r["id"] in holds:
            why = _answer_problem(holds[r["id"]], r)
            if why:
                if _team():
                    sys.exit(f"hold: invalid answer for hold {r['id']}: {why} -- refusing (fail closed)")
                bad += 1
    return bad


def _ledger_state():
    """'absent' | 'file'; anything else (broken symlink, ENOTDIR, EACCES, non-regular) refuses."""
    try:
        st = os.stat(str(LEDGER))
    except FileNotFoundError:
        try:
            os.lstat(str(LEDGER))
        except FileNotFoundError:
            # clean absence only: a broken-symlink/non-directory ANCESTOR is a blind spot, not "empty"
            try:
                _team_events().path_state(LEDGER)
            except Exception as e:
                sys.exit(f"hold: cannot inspect {LEDGER} -- refusing (fail closed): {e}")
            return "absent"
        except OSError as e:
            sys.exit(f"hold: cannot inspect {LEDGER} -- refusing (fail closed): {e}")
        sys.exit(f"hold: {LEDGER} is a broken symlink -- refusing (fail closed)")
    except OSError as e:
        sys.exit(f"hold: cannot inspect {LEDGER} -- refusing (fail closed): {e}")
    if not stat.S_ISREG(st.st_mode):
        sys.exit(f"hold: {LEDGER} is not a regular file -- refusing (fail closed)")
    return "file"


def _identity(o):
    return json.dumps({k: v for k, v in o.items() if k not in ("event_id", "event_kind", "ts")}, sort_keys=True)


def _team_recs():
    """Team-mode event records (kind 'hold'), FAIL CLOSED: any corrupt/unreadable/invalid event, or two
    non-identical answers/holds for one id (e.g. two clones answering the same hold differently),
    aborts -- an earlier approval is never accepted over unreadable or contradictory history."""
    try:
        events, _bad = _team_events().iter_events("hold", strict=True)
    except Exception as e:
        sys.exit(f"hold: team-mode history unreadable/corrupt -- refusing (fail closed): {e}")
    for o in events:
        if not _valid_rec(o):
            sys.exit(f"hold: invalid event record {o.get('event_id')} -- refusing (fail closed)")
    return events


def _check_conflicts(recs):
    seen = {}
    for r in recs:
        if r["ev"] in ("hold", "answer"):
            k = (r["ev"], r["id"])
            if k in seen and seen[k] != _identity(r):
                sys.exit(f"hold: conflicting {r['ev']} records for id {r['id']} -- refusing (fail closed); "
                         f"reconcile manually")
            seen[k] = _identity(r)


def _recs():
    # finding #6: parse tolerantly — skip malformed/incomplete lines but COUNT them, so `open` warns
    # (fail-closed) instead of a partial write silently hiding a pending decision.
    global _BAD
    _BAD = 0
    recs = []
    team = _team()
    if _ledger_state() == "file":
        try:
            raw = LEDGER.read_bytes()
        except OSError as e:
            sys.exit(f"hold: cannot read {LEDGER} -- refusing (fail closed): {e}")
        if team:
            # TEAM: strict UTF-8 -- replacement chars inside an otherwise-valid record must never
            # let corrupt history parse as a valid approval.
            try:
                text = raw.decode("utf-8")
            except UnicodeError as e:
                sys.exit(f"hold: {LEDGER} is not valid UTF-8 -- refusing (fail closed): {e}")
        else:
            text = raw.decode("utf-8", errors="replace")   # finding #5: legacy tolerates invalid UTF-8
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                o = json.loads(line)
            except ValueError:
                _BAD += 1; continue
            if _valid_rec(o):
                recs.append(o)
            else:
                _BAD += 1
    if team:
        recs += _team_recs()   # legacy history first, then chronological events
        _check_conflicts(recs)
    _BAD += _check_answers(recs)
    return recs


def _fail_closed_on_bad():
    """Decision-binding commands (answer, check-merge) refuse when the ledger has malformed lines:
    a skipped line could be the record that supersedes/contradicts an approval."""
    if _BAD:
        sys.exit(f"hold: {_BAD} malformed line(s) in {LEDGER} -- refusing (fail closed); reconcile manually")


_VERDICT_MODULE = None


def _verdict_module():
    """Dynamically loads the sibling bin/verdict.py script as a module, so hold.py can call ITS OWN
    authoritative verdict-envelope contract (`read_verdict_with_envelope`: the closed `VALID` verdict-word
    enum, plus findings-shape/location validation for a "fail" verdict) directly, rather than inventing a
    second, parallel definition of what counts as a genuinely valid checker envelope -- exactly what let
    a batch entry with garbage like {"verdict":"anything","findings":"not-a-list"} slip through before
    this fix, since a bare "does this dict have a 'verdict' key at all" check has no opinion on whether
    that value is a REAL verdict word. Every bin/ script here is otherwise a standalone single-file CLI
    by convention (no shared internal module) -- this is the one deliberate exception, loading verdict.py
    by file path (never a package-relative import, which would require bin/ to be a real Python package)
    so the two scripts can still ship and run independently. Cached after the first call."""
    global _VERDICT_MODULE
    if _VERDICT_MODULE is None:
        import importlib.util
        verdict_path = pathlib.Path(__file__).resolve().parent / "verdict.py"
        spec = importlib.util.spec_from_file_location("secondmate_hold_verdict", verdict_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _VERDICT_MODULE = module
    return _VERDICT_MODULE


def _distinct_finding_files(findings):
    """Distinct file paths referenced by a checker's own findings list (its own documented `file:line`
    tokens, per bin/checker-envelope.md) -- a faithful blast-radius proxy sourced directly from the real
    envelope, never invented: the envelope format has no explicit "blast radius" field, but the SET OF
    FILES its findings actually touch is the closest real signal it does carry. Same path-vs-URL
    exclusion as verdict.py's own `_finding_has_location` (a candidate starting with '//' is a URL
    host:port, not a path)."""
    files = set()
    if not isinstance(findings, list):
        return files
    for f in findings:
        if not isinstance(f, str):
            continue
        for m in re.finditer(r'([^\s:]+):\d+', f):
            path = m.group(1)
            if path.startswith("//"):
                continue  # URL host:port, not a file path
            files.add(path)
    return files


def _build_digest(task_id, envelope):
    """Pure formatting of an ALREADY-PARSED, ALREADY-VALIDATED verdict envelope dict into one line --
    never fails, never touches a file (reading/parsing happens earlier in `hold`'s own --entries-file
    validation, where a failure there must reject the WHOLE hold call, never render a placeholder
    digest for a missing/unparseable verdict -- see that call site). Deliberately richer than a bare
    pass/fail + count: surfaces `lens_coverage` (the closest thing this envelope format has to a
    category/tag concept -- which lenses the checker itself reports having exercised) and the distinct
    set of files its own findings flagged (the blast-radius proxy from `_distinct_finding_files` above)
    -- both read directly off the real envelope, never invented."""
    verdict = envelope.get("verdict", "UNKNOWN")
    findings = envelope.get("findings")
    n = len(findings) if isinstance(findings, list) else 0
    files = _distinct_finding_files(findings)
    lens_coverage = envelope.get("lens_coverage")
    lenses = sorted(lens_coverage.keys()) if isinstance(lens_coverage, dict) else []
    od = envelope.get("owner_decisions")
    od_suffix = f" owner_decisions={len(od)}" if isinstance(od, list) and len(od) > 0 else ""
    return (f"{task_id}: verdict={verdict} findings={n} files={len(files)} "
            f"lenses={','.join(lenses) if lenses else 'none'}{od_suffix}")


def _append(rec):
    if _team():
        # team mode: one new immutable event file, never an aggregate append; failure = failure
        try:
            path = _team_events().write_event("hold", rec)
        except Exception as e:
            sys.exit(f"hold: team-mode event write failed (no legacy fallback): {e}")
        print(f"event: {path}", file=sys.stderr)
        return
    # ONE os.write of the whole line on an O_APPEND fd (callers hold _ledger_lock for read-check-append)
    data = (json.dumps(rec) + "\n").encode("utf-8")
    fd = os.open(str(LEDGER), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        while data:
            data = data[os.write(fd, data):]
    finally:
        os.close(fd)


@contextlib.contextmanager
def _ledger_lock():
    # C-fix: serialize concurrent mutations (esp. answer's read-check-append) with an exclusive OS lock.
    if fcntl is None:
        yield; return
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with open(str(LEDGER) + ".lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def open_decisions(recs=None):
    recs = _recs() if recs is None else recs
    answered = {r["id"] for r in recs if r["ev"] == "answer"}
    return [r for r in recs if r["ev"] == "hold" and r["id"] not in answered]


def _mkid(task, q, ts, sha=""):
    # finding #11: a random nonce so two identical holds in the same second get distinct ids.
    # sha (if given) is folded into the hash too, so the id itself is bound to that state, not just
    # carried as separate metadata that could be silently ignored.
    return hashlib.sha1(f"{task}{q}{ts}{sha}{os.urandom(4).hex()}".encode()).hexdigest()[:8]


def _token(rec):
    """Deterministic provenance token for a hold record: a hash of ONLY fields already persisted in
    the ledger at hold-creation time (id, ts, task, q, sha, and batch entries if present). Never a
    stored secret -- any process that can read this record's own ledger line can always recompute the
    same token, so a Temporal retry (or anyone re-deriving it from an old ledger) never needs a
    separately-stored value, and there is nothing to backfill for pre-existing holds. Not an identity
    check: it proves the answer is bound to THIS exact persisted record, not that a human typed it."""
    batch = rec.get("batch")
    payload = {
        "id": rec["id"], "ts": rec.get("ts", ""), "task": rec.get("task", ""), "q": rec.get("q", ""),
        "sha": rec.get("sha", ""),
        "batch": sorted(
            ({"task_id": e["task_id"], "checked_sha": e["checked_sha"], "digest": e["digest"]} for e in batch),
            key=lambda e: e["task_id"]
        ) if batch else None,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def _render_anchor(r):
    # single rendering path shared by `open` and `next` -- hold-watch.sh's own parsing contract
    # depends on both emitting byte-identical anchor lines for the same hold.
    opts = r.get("opts") or []
    line = f"[{r['id']}] ({r.get('task', '?')}) {r.get('q', '?')}"
    if opts:
        line += f"   opts: {', '.join(opts)}"
    line += f"   token: {_token(r)}"
    return line


def _dupes(items):
    """Items appearing more than once in `items`, preserving nothing about order -- used to reject a
    batch answer's --approve/--reject lists outright rather than silently deduping them via a set."""
    seen = set(); dupes = set()
    for i in items:
        if i in seen:
            dupes.add(i)
        seen.add(i)
    return dupes


def _oldest_open(recs=None):
    # single-item retrieval primitive for `next`: oldest by ts, ties broken by ledger insertion order.
    rows = open_decisions(recs)
    if not rows:
        return None
    return min(enumerate(rows), key=lambda ir: (ir[1].get("ts", ""), ir[0]))[1]


def _merge_refusal(recs, hid, sha, task):
    """None if hold `hid` authorizes merging `sha` for `task`, else the reason (never writes anything)."""
    hold = next((r for r in recs if r["ev"] == "hold" and r["id"] == hid), None)
    if hold is None:
        return f"no hold with id {hid}"
    ans = next((r for r in recs if r["ev"] == "answer" and r["id"] == hid), None)
    if ans is None:
        return f"hold {hid} is not answered yet"
    if hold.get("batch") is not None:
        entry = next((e for e in hold["batch"] if e.get("task_id") == task), None)
        if entry is None:
            return f"task {task} is not part of batch hold {hid}"
        if entry.get("checked_sha") != sha:
            return f"batch hold {hid} is bound to a different sha for task {task}"
        why = _answer_problem(hold, ans)
        if why:
            return f"batch hold {hid} has an invalid answer: {why}"
        if task not in ans["approved"]:
            return f"task {task} was not approved in batch hold {hid}"
        return None
    if not sha or hold.get("sha") != sha:
        return f"hold {hid} is not bound to sha {sha}"
    return None


# ---- delta-equivalence (opt-in via SM_HOLD_DELTA_EQUIVALENCE=1; default OFF) ----
DELTA_ENV = "SM_HOLD_DELTA_EQUIVALENCE"


def _delta_enabled():
    # The legacy path-only audit exemption is not sufficient approval evidence for team mode.
    # Queue candidates can advance independently without changing the approved task SHA.
    return not _team() and os.environ.get(DELTA_ENV) == "1"


def _is_ledger_path(path):
    return path == "decisions.jsonl" or path.startswith("audit/")


def _git(repo, *args):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    return p.returncode, p.stdout


def _delta_equivalent(repo, base, held, tip, branch=""):
    """(True, info) when the hold bound to `held` may stand for `tip`: `held` is an ancestor of `tip`,
    every commit added since `held` is either a clean merge of `base` or touches only ledger paths, and
    no file the task itself changed differs between `held` and `tip`. Anything uncertain returns
    (False, reason) -- fail closed."""
    rc, out = _git(repo, "rev-parse", "--is-shallow-repository")
    if rc != 0 or out.strip() != "false":
        return False, "shallow or unknown clone: history incomplete"
    shas = {}
    for name, ref in (("held", held), ("tip", tip), ("base", base)):
        rc, out = _git(repo, "rev-parse", "--verify", "-q", ref + "^{commit}")
        if rc != 0 or not out.strip():
            return False, f"cannot resolve {name} {ref!r}"
        shas[name] = out.strip()
    if branch:
        rc, out = _git(repo, "rev-parse", "--verify", "-q", branch + "^{commit}")
        if rc != 0 or out.strip() != shas["tip"]:
            return False, "branch tip moved"
    if _git(repo, "merge-base", "--is-ancestor", shas["held"], shas["tip"])[0] != 0:
        return False, "held sha is not an ancestor of the tip (rebased, reset or force-pushed)"
    rc, out = _git(repo, "merge-base", "--all", shas["held"], shas["base"])
    mbs = out.split()
    if rc != 0 or len(mbs) != 1:
        return False, "ambiguous merge-base"
    rc, out = _git(repo, "diff", "--name-only", "-z", "--no-renames", mbs[0], shas["held"])
    if rc != 0:
        return False, "git diff failed"
    task_files = {p for p in out.split("\0") if p and not _is_ledger_path(p)}
    if not task_files:
        return False, "no non-ledger task changes to approve"
    rc, out = _git(repo, "diff", "--name-only", "-z", "--no-renames", shas["held"], shas["tip"])
    if rc != 0:
        return False, "git diff failed"
    clash = sorted({p for p in out.split("\0") if p} & task_files)
    if clash:
        return False, f"task file {clash[0]} changed after the held sha"
    rc, out = _git(repo, "rev-list", "--first-parent", "--parents", f"{shas['held']}..{shas['tip']}")
    if rc != 0:
        return False, "rev-list failed"
    absorbed = []
    for line in out.splitlines():
        fields = line.split()
        if not fields:
            continue
        commit, parents = fields[0], fields[1:]
        if len(parents) == 2:
            p1, p2 = parents
            if _git(repo, "merge-base", "--is-ancestor", p2, shas["base"])[0] != 0:
                return False, f"merge {commit[:12]} brings in a commit that is not on {base}"
            mrc, mout = _git(repo, "merge-tree", "--write-tree", p1, p2)
            trc, tout = _git(repo, "rev-parse", commit + "^{tree}")
            if mrc != 0 or trc != 0 or mout.split("\n")[0].strip() != tout.strip():
                return False, f"merge {commit[:12]} is not a clean merge (conflict resolved by hand)"
            absorbed.append(p2)
        elif len(parents) == 1:
            crc, cout = _git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "--no-renames", "-z", commit)
            if crc != 0:
                return False, f"diff-tree failed on {commit[:12]}"
            for path in (x for x in cout.split("\0") if x):
                if not _is_ledger_path(path):
                    return False, f"commit {commit[:12]} changes non-ledger path {path}, not a base merge"
        else:
            return False, "unsupported commit shape"
    return True, {"files": len(task_files), "absorbed": absorbed, "base": shas["base"]}


def _held_sha(recs, hid, task):
    """The sha an ANSWERED, APPROVED hold binds for `task`: its own sha, or the batch entry's checked_sha
    when `task` is in the answer's approved list. Empty string when none of that holds."""
    hold = next((r for r in recs if r["ev"] == "hold" and r["id"] == hid), None)
    ans = next((r for r in recs if r["ev"] == "answer" and r["id"] == hid), None)
    if hold is None or ans is None:
        return ""
    if hold.get("batch") is not None:
        entry = next((e for e in hold["batch"] if e.get("task_id") == task), None)
        if entry is None or _answer_problem(hold, ans) or task not in ans["approved"]:
            return ""
        return entry.get("checked_sha") or ""
    return hold.get("sha") or ""


def _run(argv):
    # selfcheck helper: invoke the REAL main() (real argparse, real hold/answer/next code paths, real
    # _ledger_lock/_recs/_append) against whatever LEDGER is currently pointed at, and capture the
    # result instead of reimplementing any of hold.py's own matching/serialization logic.
    out = io.StringIO()
    code = 0
    exc = None
    try:
        with contextlib.redirect_stdout(out):
            main(argv)
    except SystemExit as e:
        code = 1
        exc = e.code
    return code, out.getvalue().strip(), exc


def _selfcheck_live():
    # Runs the *actual* CLI paths (main -> hold/answer/next) against a scratch ledger in a temp dir,
    # so this selfcheck would fail if the real --sha binding / next-primitive were ever broken --
    # not a parallel reimplementation of that logic.
    global LEDGER
    orig_ledger = LEDGER
    orig_mode = os.environ.get("SM_TEAM_MODE")
    orig_auto = os.environ.get("SM_FUNES_AUTO_SYNC")
    os.environ["SM_TEAM_MODE"] = "0"   # hermetic: the selfcheck sets its OWN valid (legacy) mode
    os.environ["SM_FUNES_AUTO_SYNC"] = "0"
    tmpdir = tempfile.mkdtemp(prefix="hold-selfcheck-")
    LEDGER = pathlib.Path(tmpdir) / "decisions.jsonl"
    def mk(argv):
        # test-only helper: run a real `hold` CLI call and split its own two-line stdout shape
        # (id, then "token: TOK") into (code, id, token, exc) -- never a reimplementation of what
        # `hold` prints, just parsing it the same way a real caller reading its stdout would.
        code, out, exc = _run(argv)
        if code != 0:
            return code, None, None, exc
        lines = out.splitlines()
        return code, lines[0], lines[1][len("token: "):], exc

    try:
        # a hold created with --sha X can be validly answered with --sha X.
        code, did, tok, _ = mk(["hold", "--task", "t", "--q", "ready to merge?", "--sha", "deadbeef"])
        assert code == 0, "hold with --sha should succeed"
        code, out, _ = _run(["answer", did, "--token", tok, "--a", "merge", "--sha", "deadbeef"])
        assert code == 0, "answer with matching --sha and a correct token should succeed"
        assert did in {r["id"] for r in _recs() if r["ev"] == "answer"}, "matching-sha answer did not close the hold"
        assert "REMINDER" in out and "human" in out.lower(), "successful answer must print the genuine-human-decision reminder"

        # the same hold cannot be answered with a DIFFERENT --sha: must fail, must not append a record.
        code, did2, tok2, _ = mk(["hold", "--task", "t", "--q", "ready to merge (again)?", "--sha", "aaaa111"])
        assert code == 0
        pre_len = len(_recs())
        code, _, exc = _run(["answer", did2, "--token", tok2, "--a", "merge", "--sha", "bbbb222"])
        assert code != 0, "mismatched --sha on answer must fail"
        assert "sha" in str(exc).lower(), "mismatched-sha rejection should explain why in the error"
        assert len(_recs()) == pre_len, "rejected answer must not append any (corrupting) record"
        assert did2 in {r["id"] for r in open_decisions()}, "hold must stay open after a rejected answer"

        # backward compat: a hold created WITHOUT --sha can still be answered with no --sha required
        # (a correct --token is still required -- that part is new, not backward-compat-exempt).
        code, did3, tok3, _ = mk(["hold", "--task", "t", "--q", "no sha here"])
        assert code == 0
        code, _, _ = _run(["answer", did3, "--token", tok3, "--a", "ok"])
        assert code == 0, "answering a no-sha hold with no --sha must still work (backward compat)"

        # ---- provenance token: required, deterministic, re-derivable from the ledger alone ----
        code, tk_id, tk_tok, _ = mk(["hold", "--task", "t", "--q", "token test?"])
        assert code == 0

        # (d) the token must be independently re-derivable from the PERSISTED ledger record ALONE --
        # read the ledger fresh off disk (never relying on any in-memory state carried across the
        # hold/answer calls) and recompute; it must match exactly what `hold` printed.
        persisted = next(r for r in _recs() if r["ev"] == "hold" and r["id"] == tk_id)
        assert _token(persisted) == tk_tok, "the token must be re-derivable from the persisted ledger record alone"

        # (a) a correct, re-derived token is accepted.
        code, _, _ = _run(["answer", tk_id, "--token", tk_tok, "--a", "ok"])
        assert code == 0, "a correct, re-derived token must be accepted"

        # (b) a missing token must be rejected with a clear, distinct error -- never silently accepted,
        # never silently falls back to the old no-token behavior.
        code, tk_id2, _tk_tok2, _ = mk(["hold", "--task", "t", "--q", "token test 2?"])
        assert code == 0
        pre_len = len(_recs())
        code, _, exc = _run(["answer", tk_id2, "--a", "ok"])
        assert code != 0, "a missing --token must be rejected"
        assert "token" in str(exc).lower(), "the missing-token rejection should name the problem"
        assert len(_recs()) == pre_len, "a rejected missing-token answer must not append any record"

        # (c) a token derived from a DIFFERENT hold's own fields (not just any wrong string) must be
        # rejected, and the mismatch error must never echo the expected token value (no guessing oracle).
        code, tk_id3, _tk_tok3, _ = mk(["hold", "--task", "t", "--q", "token test 3?"])
        assert code == 0
        real_tok3 = _token(next(r for r in _recs() if r["ev"] == "hold" and r["id"] == tk_id3))
        pre_len = len(_recs())
        code, _, exc = _run(["answer", tk_id3, "--token", tk_tok, "--a", "ok"])  # tk_tok belongs to tk_id, not tk_id3
        assert code != 0, "a token derived from a different hold's own fields must be rejected"
        assert "token" in str(exc).lower(), "the wrong-token rejection should name the problem"
        assert real_tok3 not in str(exc), "a mismatch error must never echo the expected token (no guessing oracle)"
        assert len(_recs()) == pre_len, "a rejected wrong-token answer must not append any record"

        # `next` returns exactly the single oldest still-open hold when several are open, and reports
        # "(no open decisions)" once none remain.
        LEDGER.write_text("")  # clean ledger for a controlled `next` scenario
        _append({"ev": "hold", "id": "n1", "ts": "2024-01-01T00:00:00", "task": "t", "q": "first", "opts": []})
        _append({"ev": "hold", "id": "n2", "ts": "2024-01-02T00:00:00", "task": "t", "q": "second", "opts": []})
        tok_n1 = _token(next(r for r in _recs() if r["id"] == "n1"))
        tok_n2 = _token(next(r for r in _recs() if r["id"] == "n2"))
        code, out, _ = _run(["next"])
        assert code == 0 and out.startswith("[n1]"), "next must return the single oldest open hold"
        code, _, _ = _run(["answer", "n1", "--token", tok_n1, "--a", "done"])
        assert code == 0
        code, out, _ = _run(["next"])
        assert code == 0 and out.startswith("[n2]"), "next must advance once the oldest hold is answered"
        code, _, _ = _run(["answer", "n2", "--token", tok_n2, "--a", "done"])
        assert code == 0
        code, out, _ = _run(["next"])
        assert code != 0, "next with no open holds must exit nonzero (no open decisions)"

        # ---- batch holds ----
        vdir = pathlib.Path(tmpdir) / "verdicts"
        vdir.mkdir()
        v_pass = vdir / "pass.out"
        v_pass.write_text("some checker prose\n```json\n"
                           '{"verdict":"pass","findings":[],"diagnostic":""}' + "\n```\n")
        v_fail = vdir / "fail.out"
        v_fail.write_text("prose\n```json\n"
                           '{"verdict":"fail","findings":["a.py:1 bug","b.py:2 bug"],"diagnostic":""}'
                           + "\n```\nmore trailing prose after the fence\n")
        entries_file = pathlib.Path(tmpdir) / "entries.json"
        entries_file.write_text(json.dumps([
            {"task_id": "batch-a", "checked_sha": "sha-a", "checker_verdict_path": str(v_pass)},
            {"task_id": "batch-b", "checked_sha": "sha-b", "checker_verdict_path": str(v_fail)},
        ]))
        code, bdid, bdid_tok, _ = mk(["hold", "--task", "batch-1", "--q", "merge batch?",
                                      "--entries-file", str(entries_file)])
        assert code == 0, "a well-formed --entries-file batch hold should succeed"
        brec = next(r for r in _recs() if r["ev"] == "hold" and r["id"] == bdid)
        assert "sha" not in brec, "a batch hold must not carry a single top-level sha"
        assert len(brec["batch"]) == 2, "batch hold must carry both entries"
        digest_by_task = {e["task_id"]: e["digest"] for e in brec["batch"]}
        assert digest_by_task["batch-a"] == "batch-a: verdict=pass findings=0 files=0 lenses=none", (
            f"digest must be machine-derived from the real verdict envelope, got {digest_by_task['batch-a']!r}")
        assert digest_by_task["batch-b"] == "batch-b: verdict=fail findings=2 files=2 lenses=none", (
            f"digest must reflect the real findings count and the distinct files those findings flagged "
            f"(blast-radius proxy), got {digest_by_task['batch-b']!r}")

        # a digest with lens_coverage present must surface those lenses -- the closest thing the envelope
        # format has to a category/tag concept -- proving the digest is demonstrably richer than a bare
        # pass/fail + count, not just a differently-worded bare count.
        v_lens = vdir / "lens.out"
        v_lens.write_text("```json\n" +
                           '{"verdict":"fail","findings":["x.py:5 issue"],'
                           '"lens_coverage":{"risk-flagging":true,"qa/coverage":true}}' + "\n```\n")
        entries_lens = pathlib.Path(tmpdir) / "entries_lens.json"
        entries_lens.write_text(json.dumps([
            {"task_id": "batch-lens", "checked_sha": "sha-lens", "checker_verdict_path": str(v_lens)},
        ]))
        code, bdid_lens, _bdid_lens_tok, _ = mk(["hold", "--task", "batch-lens-1", "--q", "merge?",
                                                  "--entries-file", str(entries_lens)])
        assert code == 0
        brec_lens = next(r for r in _recs() if r["ev"] == "hold" and r["id"] == bdid_lens)
        assert brec_lens["batch"][0]["digest"] == (
            "batch-lens: verdict=fail findings=1 files=1 lenses=qa/coverage,risk-flagging"), (
            f"digest must surface lens_coverage's own lens names, got {brec_lens['batch'][0]['digest']!r}")

        # owner_decisions=N is surfaced in batch digest ONLY when owner_decisions is non-empty
        v_od = vdir / "od.out"
        v_od.write_text("```json\n" +
                         '{"verdict":"pass","findings":[],"owner_decisions":["src/a.py:3 spec silent"],'
                         '"lens_coverage":{"qa/coverage":true}}' + "\n```\n")
        entries_od = pathlib.Path(tmpdir) / "entries_od.json"
        entries_od.write_text(json.dumps([
            {"task_id": "batch-od", "checked_sha": "sha-od", "checker_verdict_path": str(v_od)},
        ]))
        code, bdid_od, _bdid_od_tok, _ = mk(["hold", "--task", "batch-od-1", "--q", "merge?",
                                              "--entries-file", str(entries_od)])
        assert code == 0
        brec_od = next(r for r in _recs() if r["ev"] == "hold" and r["id"] == bdid_od)
        assert brec_od["batch"][0]["digest"] == (
            "batch-od: verdict=pass findings=0 files=0 lenses=qa/coverage owner_decisions=1"), (
            f"digest must append owner_decisions=1 when non-empty, got {brec_od['batch'][0]['digest']!r}")

        # --entries-file and --sha are mutually exclusive.
        code, _, exc = _run(["hold", "--task", "t", "--q", "q", "--sha", "x",
                              "--entries-file", str(entries_file)])
        assert code != 0, "--entries-file and --sha together must be rejected"

        # a batch entry with NO checker_verdict_path must reject the WHOLE hold call -- no ledger write,
        # never a placeholder "UNKNOWN" digest. A human must never be able to approve/merge an entry with
        # no real verdict artifact behind its digest.
        entries_missing = pathlib.Path(tmpdir) / "entries_missing.json"
        entries_missing.write_text(json.dumps([
            {"task_id": "batch-nopath", "checked_sha": "sha-x"},
        ]))
        pre_len = len(_recs())
        code, _, exc = _run(["hold", "--task", "t", "--q", "q", "--entries-file", str(entries_missing)])
        assert code != 0, "a batch entry with no checker_verdict_path must be rejected"
        assert len(_recs()) == pre_len, "a rejected --entries-file hold must not append any record"

        # a checker_verdict_path that doesn't exist on disk must also reject the whole call.
        entries_unreadable = pathlib.Path(tmpdir) / "entries_unreadable.json"
        entries_unreadable.write_text(json.dumps([
            {"task_id": "batch-noread", "checked_sha": "sha-x",
             "checker_verdict_path": str(vdir / "does-not-exist.out")},
        ]))
        pre_len = len(_recs())
        code, _, exc = _run(["hold", "--task", "t", "--q", "q", "--entries-file", str(entries_unreadable)])
        assert code != 0, "an unreadable checker_verdict_path must be rejected"
        assert len(_recs()) == pre_len, "a rejected --entries-file hold must not append any record"

        # a checker_verdict_path whose content has no parseable verdict envelope must also reject the
        # whole call -- never render a placeholder "UNKNOWN" digest and open the hold anyway.
        v_bad = vdir / "unparseable.out"
        v_bad.write_text("no envelope here at all, just prose\n")
        entries_unparseable = pathlib.Path(tmpdir) / "entries_unparseable.json"
        entries_unparseable.write_text(json.dumps([
            {"task_id": "batch-c", "checked_sha": "sha-c", "checker_verdict_path": str(v_bad)},
        ]))
        pre_len = len(_recs())
        code, _, exc = _run(["hold", "--task", "t", "--q", "q", "--entries-file", str(entries_unparseable)])
        assert code != 0, "an unparseable checker_verdict_path must be rejected, never open a hold anyway"
        assert len(_recs()) == pre_len, "a rejected --entries-file hold must not append any record"

        # a checker_verdict_path containing arbitrary JSON that merely HAS a "verdict" key -- but whose
        # value is not a genuinely valid verdict word, and whose "findings" isn't even a list -- must be
        # rejected exactly like an unparseable one. This is the precise regression this fix guards: a
        # bare "does this dict have a 'verdict' key" check (the old, too-loose validation) would have
        # ACCEPTED this and recorded a bogus digest; reusing verdict.py's own closed VALID enum rejects
        # it, since "anything" is not in {"pass","fail","error","refused"}.
        v_garbage = vdir / "garbage.out"
        v_garbage.write_text('{"verdict":"anything","findings":"not-a-list"}\n')
        entries_garbage = pathlib.Path(tmpdir) / "entries_garbage.json"
        entries_garbage.write_text(json.dumps([
            {"task_id": "batch-garbage", "checked_sha": "sha-g", "checker_verdict_path": str(v_garbage)},
        ]))
        pre_len = len(_recs())
        code, _, exc = _run(["hold", "--task", "t", "--q", "q", "--entries-file", str(entries_garbage)])
        assert code != 0, (
            "a verdict envelope with a non-enum verdict word and non-list findings must be rejected, "
            "not accepted with a bogus digest")
        assert len(_recs()) == pre_len, "a rejected --entries-file hold must not append any record"

        # A SUBTLER case of the same finding: verdict.py itself still returns a NON-None envelope for a
        # "fail" verdict with an EMPTY findings array (it just also reports "ambiguous", not "fail", as
        # the verdict word) -- so checking only "envelope is None" would wrongly ACCEPT this. Reusing
        # verdict.py's own VALID enum check (verdict_word not in VALID) is what actually catches it,
        # since "ambiguous" is not one of {"pass","fail","error","refused"}. This is exactly the same
        # invalid-envelope class verdict.py itself rejects everywhere else in this codebase.
        v_emptyfindings = vdir / "emptyfindings.out"
        v_emptyfindings.write_text('{"verdict":"fail","findings":[]}\n')
        entries_emptyfindings = pathlib.Path(tmpdir) / "entries_emptyfindings.json"
        entries_emptyfindings.write_text(json.dumps([
            {"task_id": "batch-ef", "checked_sha": "sha-ef", "checker_verdict_path": str(v_emptyfindings)},
        ]))
        pre_len = len(_recs())
        code, _, exc = _run(["hold", "--task", "t", "--q", "q", "--entries-file", str(entries_emptyfindings)])
        assert code != 0, (
            "a 'fail' verdict with an empty findings array is invalid per verdict.py's own rules and "
            "must be rejected, even though verdict.py still returns a non-None envelope for it")
        assert len(_recs()) == pre_len, "a rejected --entries-file hold must not append any record"

        # the hard, non-tunable N=10 concurrent-batch cap: 11 OTHERWISE-FULLY-VALID entries (real
        # checked_sha, real parseable checker_verdict_path each) must still be rejected outright -- every
        # entry here would individually pass every other validation, isolating the cap itself as the
        # only thing that can reject this batch (a weaker fixture with e.g. missing checker_verdict_path
        # would be rejected for the wrong reason even with the cap check removed entirely).
        entries_toomany = pathlib.Path(tmpdir) / "entries_toomany.json"
        entries_toomany.write_text(json.dumps(
            [{"task_id": f"cap-{i}", "checked_sha": "sha-x", "checker_verdict_path": str(v_pass)}
             for i in range(11)]))
        pre_len = len(_recs())
        code, _, exc = _run(["hold", "--task", "t", "--q", "q", "--entries-file", str(entries_toomany)])
        assert code != 0, "an --entries-file batch of 11 otherwise-valid entries must be rejected (N=10 hard cap)"
        assert len(_recs()) == pre_len, "a rejected over-cap --entries-file hold must not append any record"

        # a batch hold cannot be answered with --a.
        pre_len = len(_recs())
        code, _, exc = _run(["answer", bdid, "--token", bdid_tok, "--a", "yes"])
        assert code != 0, "a batch hold must reject --a"
        assert len(_recs()) == pre_len, "a rejected batch answer must not append any record"

        # a batch hold's answer must classify EVERY entry -- missing one is rejected.
        code, _, exc = _run(["answer", bdid, "--token", bdid_tok, "--approve", "batch-a"])
        assert code != 0, "an incomplete batch classification (missing batch-b) must be rejected"
        assert "batch-b" in str(exc), "the rejection should name the unclassified task-id"

        # an unknown task-id in --approve/--reject must be rejected.
        code, _, exc = _run(["answer", bdid, "--token", bdid_tok, "--approve", "batch-a,batch-b,not-in-batch"])
        assert code != 0, "an unknown task-id in --approve must be rejected"

        # a task-id in BOTH --approve and --reject must be rejected.
        code, _, exc = _run(["answer", bdid, "--token", bdid_tok, "--approve", "batch-a,batch-b", "--reject", "batch-a"])
        assert code != 0, "a task-id classified in both --approve and --reject must be rejected"

        # a DUPLICATE task-id WITHIN a single --approve (or --reject) list must be rejected outright --
        # never silently deduped via a set, which would corrupt an otherwise-auditable classification.
        code, _, exc = _run(["answer", bdid, "--token", bdid_tok, "--approve", "batch-a,batch-a", "--reject", "batch-b"])
        assert code != 0, "a duplicate task-id within --approve must be rejected"
        assert "batch-a" in str(exc), "the rejection should name the duplicated task-id"
        code, _, exc = _run(["answer", bdid, "--token", bdid_tok, "--approve", "batch-a", "--reject", "batch-b,batch-b"])
        assert code != 0, "a duplicate task-id within --reject must be rejected"
        assert "batch-b" in str(exc), "the rejection should name the duplicated task-id"

        # the real, complete classification succeeds and records structured approved/rejected lists.
        code, out, _ = _run(["answer", bdid, "--token", bdid_tok, "--approve", "batch-a", "--reject", "batch-b"])
        assert code == 0, "a complete, non-overlapping batch classification must succeed"
        assert "1 approved" in out and "1 rejected" in out, "the reminder should summarize the split"
        arec = next(r for r in _recs() if r["ev"] == "answer" and r["id"] == bdid)
        assert arec["approved"] == ["batch-a"] and arec["rejected"] == ["batch-b"], (
            "batch answer must record structured approved/rejected lists, not freeform prose")
        assert bdid not in {r["id"] for r in open_decisions()}, "an answered batch hold must no longer be open"

        # ---- check-merge: read-only merge authorization (answered AND bound to the exact sha) ----
        code, did, tok, _ = mk(["hold", "--task", "t", "--q", "merge?", "--sha", "deadbeef"])
        assert code == 0 and _run(["answer", did, "--token", tok, "--a", "yes", "--sha", "deadbeef"])[0] == 0
        code, did2, _tok, _ = mk(["hold", "--task", "t", "--q", "still open?", "--sha", "aaaa111"])
        code, did3, tok3, _ = mk(["hold", "--task", "t", "--q", "no sha"])
        assert code == 0 and _run(["answer", did3, "--token", tok3, "--a", "ok"])[0] == 0
        pre_len = len(_recs())
        code, _, _ = _run(["check-merge", "--id", did, "--sha", "deadbeef", "--task", "t"])
        assert code == 0, "answered single hold bound to exactly this sha must authorize"
        code, _, exc = _run(["check-merge", "--id", did, "--sha", "deadbee0", "--task", "t"])
        assert code != 0 and "not bound" in str(exc), "a different sha must be refused"
        code, _, exc = _run(["check-merge", "--id", did2, "--sha", "aaaa111", "--task", "t"])
        assert code != 0 and "not answered" in str(exc), "an UNANSWERED hold must be refused"
        code, _, exc = _run(["check-merge", "--id", did3, "--sha", "deadbeef", "--task", "t"])
        assert code != 0, "a hold with no bound sha must be refused"
        code, _, exc = _run(["check-merge", "--id", "nope0000", "--sha", "deadbeef", "--task", "t"])
        assert code != 0 and "no hold" in str(exc), "an unknown hold id must be refused"
        code, _, _ = _run(["check-merge", "--id", bdid, "--sha", "sha-a", "--task", "batch-a"])
        assert code == 0, "batch: approved task with its own checked_sha must authorize"
        code, _, exc = _run(["check-merge", "--id", bdid, "--sha", "sha-b", "--task", "batch-b"])
        assert code != 0 and "not approved" in str(exc), "batch: a REJECTED task must be refused even with the right sha"
        code, _, exc = _run(["check-merge", "--id", bdid, "--sha", "sha-b", "--task", "batch-a"])
        assert code != 0 and "different sha" in str(exc), "batch: another entry's sha must be refused"
        code, _, exc = _run(["check-merge", "--id", bdid, "--sha", "sha-a", "--task", "ghost"])
        assert code != 0 and "not part of" in str(exc), "batch: a task outside the batch must be refused"
        assert len(_recs()) == pre_len, "check-merge must never write to the ledger"

        # a SINGLE-task hold must reject --approve/--reject.
        code, did4, did4_tok, _ = mk(["hold", "--task", "t", "--q", "single again"])
        assert code == 0
        code, _, exc = _run(["answer", did4, "--token", did4_tok, "--approve", "whatever"])
        assert code != 0, "a single-task hold must reject --approve/--reject"

        # `open` must render a batch hold's per-task-id entries (task-id, checked_sha, digest), not just
        # its top-level question.
        code, out, _ = _run(["open"])
        assert "batch-lens" in out and "sha-lens" in out and "qa/coverage" in out, (
            "open must surface a batch hold's per-task-id entries, not just its top-level question")

        # parallel writers: 8 real `hold` processes against one ledger -> every record present, whole, distinct id.
        import subprocess
        par = pathlib.Path(tmpdir) / "par.jsonl"
        procs = [subprocess.Popen([sys.executable, os.path.abspath(__file__), "hold", "--task", f"par-{i}", "--q", f"q {i}"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  env=dict(os.environ, SM_HOLD_LEDGER=str(par))) for i in range(8)]
        for pr in procs:
            _, err = pr.communicate()
            assert pr.returncode == 0, err
        par_recs = [json.loads(x) for x in par.read_text().split("\n")[:-1]]
        assert sorted(r["task"] for r in par_recs) == sorted(f"par-{i}" for i in range(8)), par_recs
        assert len({r["id"] for r in par_recs}) == 8, "hold ids must be distinct"
    finally:
        LEDGER = orig_ledger
        if orig_mode is None:
            os.environ.pop("SM_TEAM_MODE", None)
        else:
            os.environ["SM_TEAM_MODE"] = orig_mode
        if orig_auto is None:
            os.environ.pop("SM_FUNES_AUTO_SYNC", None)
        else:
            os.environ["SM_FUNES_AUTO_SYNC"] = orig_auto
        shutil.rmtree(tmpdir, ignore_errors=True)


def main(argv):
    p = argparse.ArgumentParser(description="durable human-gate decisions")
    sub = p.add_subparsers(dest="cmd", required=True)
    h = sub.add_parser("hold"); h.add_argument("--task", required=True); h.add_argument("--q", required=True); h.add_argument("--opts", default=""); h.add_argument("--sha", default=""); h.add_argument("--entries-file", default="")
    a = sub.add_parser("answer"); a.add_argument("id"); a.add_argument("--token", default=None); a.add_argument("--a", default=None); a.add_argument("--sha", default=""); a.add_argument("--approve", default=None); a.add_argument("--reject", default=None)
    c = sub.add_parser("check-merge"); c.add_argument("--id", required=True); c.add_argument("--sha", required=True); c.add_argument("--task", required=True); c.add_argument("--repo", default="."); c.add_argument("--base", default="main"); c.add_argument("--branch", default="")
    sub.add_parser("open"); sub.add_parser("next"); sub.add_parser("selfcheck")
    args = p.parse_args(argv)
    if args.cmd != "selfcheck":
        _team()   # invalid SM_TEAM_MODE rejects BEFORE any lock/ledger/event write

    if args.cmd == "hold":
        if args.entries_file and args.sha:
            sys.exit("--entries-file (a consolidated batch hold) and --sha (a single-task hold) are "
                      "mutually exclusive -- a batch hold carries its own per-entry checked-sha instead")
        batch = None
        if args.entries_file:
            try:
                raw = json.loads(pathlib.Path(args.entries_file).read_text())
            except (OSError, ValueError) as e:
                sys.exit(f"--entries-file {args.entries_file!r} could not be read/parsed as JSON: {e}")
            if not isinstance(raw, list) or not raw:
                sys.exit(f"--entries-file {args.entries_file!r} must contain a non-empty JSON list of entries")
            if len(raw) > 10:
                sys.exit(f"--entries-file has {len(raw)} entries, exceeding the hard, non-tunable "
                          f"N=10 concurrent-batch cap")
            batch = []
            seen_ids = set()
            for i, entry in enumerate(raw):
                if not isinstance(entry, dict):
                    sys.exit(f"--entries-file entry #{i} is not a JSON object")
                tid = entry.get("task_id")
                if not _valid_task_id(tid):
                    sys.exit(f"--entries-file entry #{i} has an invalid or missing task_id {tid!r}")
                if tid in seen_ids:
                    sys.exit(f"--entries-file has a duplicate task_id {tid!r}")
                seen_ids.add(tid)
                csha = entry.get("checked_sha")
                if not csha or not isinstance(csha, str):
                    sys.exit(f"--entries-file entry for task_id {tid!r} is missing a non-empty checked_sha")
                # every batch entry MUST have a real, parseable verdict artifact behind its digest -- a
                # human must never be able to approve/merge an entry whose digest was never actually
                # sourced from anything (see _build_digest's own docstring for why this validation lives
                # HERE, before any ledger write, rather than inside a "never fails" digest builder).
                cvp = entry.get("checker_verdict_path")
                if not cvp or not isinstance(cvp, str):
                    sys.exit(f"--entries-file entry for task_id {tid!r} is missing a checker_verdict_path "
                              f"-- every batch entry must have a real verdict artifact behind its digest")
                try:
                    text = pathlib.Path(cvp).read_text(errors="replace")
                except OSError as e:
                    sys.exit(f"--entries-file entry for task_id {tid!r}: checker_verdict_path {cvp!r} "
                              f"could not be read: {e}")
                # Reuse verdict.py's OWN authoritative envelope contract directly -- never a second,
                # looser definition of "valid envelope" (a bare {"verdict": <any string>} dict is NOT
                # enough; the verdict word itself must be one of verdict.py's closed VALID enum, and a
                # "fail" verdict must carry real, located findings, exactly as verdict.py enforces
                # everywhere else in this codebase).
                vmod = _verdict_module()
                verdict_word, _exit_code, envelope = vmod.read_verdict_with_envelope(text)
                if envelope is None or verdict_word not in vmod.VALID:
                    sys.exit(f"--entries-file entry for task_id {tid!r}: checker_verdict_path {cvp!r} "
                              f"does not contain a genuinely valid verdict envelope (verdict.py reports "
                              f"{verdict_word!r}) -- refusing to open a hold with no real verdict behind it")
                digest = _build_digest(tid, envelope)
                batch.append({"task_id": tid, "checked_sha": csha, "digest": digest})
        with _ledger_lock():
            ts = time.strftime("%Y-%m-%dT%H:%M:%S")
            extra = args.sha if batch is None else json.dumps(sorted(e["task_id"] for e in batch))
            did = _mkid(args.task, args.q, ts, extra)
            rec = {"ev": "hold", "id": did, "ts": ts, "task": args.task, "q": args.q,
                   "opts": [o for o in args.opts.split("|") if o]}
            if args.sha:   # only add the key when given, so old ledgers with no "sha" key stay the same shape
                rec["sha"] = args.sha
            if batch is not None:
                rec["batch"] = batch
            _append(rec)
        print(did)
        print(f"token: {_token(rec)}")
        # Best-effort background memory flush at durable human-gate checkpoints (skipping
        # internal handover holds under `secondmate-handover/` or when explicitly disabled).
        if (
            os.environ.get("SM_FUNES_AUTO_SYNC", "").strip() != "0"
            and os.environ.get("SM_FUNES_MEMORY", "") in ("", "1")
        ):
            try:
                ledger_abs = pathlib.Path(os.path.abspath(str(LEDGER)))
                if "secondmate-handover" not in ledger_abs.parts:
                    auto_script = pathlib.Path(__file__).resolve().parent / "auto-sync-memory.py"
                    if auto_script.is_file():
                        subprocess.run(
                            [sys.executable, "-B", "-S", str(auto_script), "--trigger", "hold"],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=3,
                            check=False,
                        )
            except Exception:
                pass
    elif args.cmd == "answer":
        with _ledger_lock():   # C-fix: read-check-append is atomic vs concurrent answers
            recs = _recs()
            _fail_closed_on_bad()
            hold_by_id = {r["id"]: r for r in recs if r["ev"] == "hold"}
            answered = {r["id"] for r in recs if r["ev"] == "answer"}
            if args.id not in hold_by_id:
                sys.exit(f"no decision with id {args.id}")
            if args.id in answered:  # finding #12: don't append a contradictory answer to a closed decision
                sys.exit(f"decision {args.id} is already answered")
            hold_rec = hold_by_id[args.id]
            # the provenance token proves this answer is bound to the exact hold record that was
            # actually surfaced (via hold/open/next) -- never silently accepted missing, never
            # silently falls back to the old no-token behavior. The mismatch error deliberately does
            # NOT echo the expected token (that would turn the error into a guessing oracle).
            if not args.token:
                sys.exit(f"decision {args.id} requires --token (printed by `hold`, `open`, and `next` "
                          f"next to this exact hold) -- a bare id is not proof the answer is bound to "
                          f"the hold actually surfaced")
            if args.token != _token(hold_rec):
                sys.exit(f"decision {args.id}: --token does not match this hold's own record -- "
                          f"refusing to attach an answer that wasn't derived from the hold actually "
                          f"surfaced to a human")
            batch = hold_rec.get("batch")
            if batch is not None:
                if args.a is not None:
                    sys.exit(f"decision {args.id} is a consolidated BATCH hold -- answer it with "
                              f"--approve/--reject, not --a")
                if args.sha:
                    sys.exit(f"decision {args.id} is a consolidated BATCH hold -- it has no single "
                              f"top-level sha to match (each entry already carries its own checked_sha)")
                # LISTS, not sets -- a duplicate within one list (or split across both) must be REJECTED,
                # never silently coerced away by a set's own dedup. Every task-id must be classified
                # EXACTLY once for this to be an auditable, unambiguous decision.
                approve_list = [t for t in (args.approve or "").split(",") if t]
                reject_list = [t for t in (args.reject or "").split(",") if t]
                approve_dupes = _dupes(approve_list)
                if approve_dupes:
                    sys.exit(f"decision {args.id}: task-id(s) {sorted(approve_dupes)} appear more than "
                              f"once in --approve")
                reject_dupes = _dupes(reject_list)
                if reject_dupes:
                    sys.exit(f"decision {args.id}: task-id(s) {sorted(reject_dupes)} appear more than "
                              f"once in --reject")
                approve_ids = set(approve_list)
                reject_ids = set(reject_list)
                batch_ids = {e["task_id"] for e in batch}
                overlap = approve_ids & reject_ids
                if overlap:
                    sys.exit(f"decision {args.id}: task-id(s) {sorted(overlap)} appear in BOTH "
                              f"--approve and --reject")
                unknown = (approve_ids | reject_ids) - batch_ids
                if unknown:
                    sys.exit(f"decision {args.id}: task-id(s) {sorted(unknown)} are not part of this "
                              f"batch hold's entries")
                missing = batch_ids - (approve_ids | reject_ids)
                if missing:
                    sys.exit(f"decision {args.id}: task-id(s) {sorted(missing)} were not classified -- "
                              f"every task-id in the batch must be approved or rejected")
                ts = time.strftime("%Y-%m-%dT%H:%M:%S")
                _append({"ev": "answer", "id": args.id, "ts": ts,
                         "approved": sorted(approve_ids), "rejected": sorted(reject_ids)})
            else:
                if args.a is None:
                    sys.exit(f"decision {args.id} is a single-task hold -- answer it with --a")
                if args.approve is not None or args.reject is not None:
                    sys.exit(f"decision {args.id} is a single-task hold -- it does not take "
                              f"--approve/--reject")
                # finding: a hold created with --sha binds the id to that state; answer must match it
                # exactly, so a human's decision can't be silently reattached to a later, different code
                # state.
                hold_sha = hold_rec.get("sha")
                if hold_sha and args.sha != hold_sha:
                    sys.exit(f"decision {args.id} was held at sha {hold_sha}, but answer supplied sha "
                             f"{args.sha or '(none)'} -- refusing to attach an answer to a different code state")
                _append({"ev": "answer", "id": args.id, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "a": args.a})
        # advisory echo, printed only on a successful answer -- a self-answered hold (no genuine human
        # behind the decision) is a real, recorded incident class (searchable via
        # `bin/audit-log.py search "self-answered"`); this can't verify who is actually at the
        # keyboard, it can only remind whoever ran this command.
        if batch is not None:
            print(f"REMINDER: decision {args.id} is now answered ({len(approve_ids)} approved, "
                  f"{len(reject_ids)} rejected) -- this should represent a genuine human decision, not a "
                  f"self-answered hold (see audit/decision/ via bin/audit-log.py search for past "
                  f"incidents of that).")
        else:
            print(f"REMINDER: decision {args.id} is now answered -- this should represent a genuine human "
                  f"decision, not a self-answered hold (see audit/decision/ via bin/audit-log.py search "
                  f"for past incidents of that).")
    elif args.cmd == "check-merge":
        recs = _recs()
        _fail_closed_on_bad()
        why = _merge_refusal(recs, args.id, args.sha, args.task)
        if not why:
            return
        held = _held_sha(recs, args.id, args.task)
        if not (_delta_enabled() and held and held != args.sha):
            sys.exit(f"check-merge refused: {why}")
        ok, info = _delta_equivalent(args.repo, args.base, held, args.sha, args.branch)
        if not ok:
            sys.exit(f"check-merge refused: {why}; delta-equivalence refused: {info}")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        with _ledger_lock():
            _append({"ev": "hold_reused", "id": args.id, "ts": ts, "task": args.task, "from_sha": held,
                     "to_sha": args.sha, "base": args.base, "files_compared": info["files"],
                     "absorbed_base": info["absorbed"]})
        print(f"check-merge: hold {args.id} reused for sha {args.sha} (held at {held}): "
              f"{info['files']} task file(s) compared; absorbed base commit(s): "
              f"{', '.join(x[:12] for x in info['absorbed']) or 'none'}", file=sys.stderr)
    elif args.cmd == "open":
        rows = open_decisions()
        if not rows and _BAD == 0:
            print("(no open decisions)", file=sys.stderr)  # stderr: keeps SessionStart-hook stdout clean when empty
        for r in rows:
            print(_render_anchor(r))
            for e in (r.get("batch") or []):
                print(f"    - {e['task_id']} (checked_sha={e['checked_sha']}) {e['digest']}")
        if _BAD:  # surface corruption on stdout so the SessionStart hook shows it — never fail open
            print(f"WARNING: {_BAD} malformed line(s) in {LEDGER} — ledger may be corrupt; reconcile manually.")
    elif args.cmd == "next":
        # single-item serialization primitive: whatever calls this gets exactly one open decision to
        # act on, oldest first, by construction -- not by caller discipline over the full `open` list.
        row = _oldest_open()
        if row is None:
            print("(no open decisions)", file=sys.stderr)  # same convention as `open`'s empty case
            sys.exit(1)
        print(_render_anchor(row))
        for e in (row.get("batch") or []):
            print(f"    - {e['task_id']} (checked_sha={e['checked_sha']}) {e['digest']}")
    elif args.cmd == "selfcheck":
        recs = [{"ev": "hold", "id": "a", "task": "t", "q": "q1", "opts": []},
                {"ev": "hold", "id": "b", "task": "t", "q": "q2", "opts": []},
                {"ev": "answer", "id": "a", "a": "yes"}]
        assert [r["id"] for r in open_decisions(recs)] == ["b"], "open-fold broken"
        assert _oldest_open(recs)["id"] == "b", "next-primitive broken (should return the single oldest open hold)"
        assert _oldest_open([]) is None, "next-primitive should report no open holds when there are none"
        _selfcheck_live()
        print("ok")


if __name__ == "__main__":
    main(sys.argv[1:])
