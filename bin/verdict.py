#!/usr/bin/env python3
# ponytail: prefer the fenced ```json envelope; else top-level {verdict} objects; fail-closed on conflict.
"""verdict.py -- read a checker's output, extract its JSON verdict envelope, branch deterministically.

  verdict.py [FILE]   # FILE or stdin = checker output; prints the verdict word
                      # exit: 0=pass  1=fail  2=error/refused/ambiguous/malformed
  verdict.py --lenses <comma-separated-list> [FILE]  # additionally cross-check lens_coverage
  verdict.py selfcheck

The checker is instructed to END with a fenced ```json {"verdict":...} block, so we prefer verdicts found
inside fenced blocks. If there are none, we fall back to scanning TOP-LEVEL {...} objects only — never nested
ones, so a stray "verdict" key buried in prose or structured data can't be mistaken for the envelope.
Conflicting verdicts fail closed (ambiguous). The supervisor branches on the exit code, not the prose.
"""
import json, re, sys, os, time, argparse, pathlib, posixpath, contextlib, subprocess
sys.dont_write_bytecode = True
try:
    import fcntl
except ImportError:  # non-Unix (e.g. Windows) -> best-effort, no locking
    fcntl = None

VALID = {"pass", "fail", "error", "refused"}
EXIT = {"pass": 0, "fail": 1, "error": 2, "refused": 2, "malformed": 2, "ambiguous": 2}

def _default_lens_ledger_path():
    """Resolve the default ledger location when SM_LENS_COVERAGE_LEDGER is unset. Anchoring to plain CWD
    is fragile: a checker round invoked from a pane/shell whose ambient CWD isn't the intended worktree
    would resolve this to the wrong repo's audit/ directory (this happened for real this session). Same
    fix as bin/claim-ledger.py's _default_ledger_path(): anchor via `git rev-parse --git-common-dir`, whose
    parent is the one physical location every worktree of a repo agrees on -- except for a bare repo or a
    submodule, where common-dir's own basename isn't literally '.git', so we anchor AT common-dir itself
    instead of its parent (same one-basename-check rule, no extra --is-bare-repository call)."""
    try:
        out = subprocess.run(["git", "rev-parse", "--git-common-dir"], capture_output=True, text=True)
        if out.returncode == 0 and out.stdout.strip():
            common_dir = pathlib.Path(out.stdout.strip())
            if not common_dir.is_absolute():
                common_dir = pathlib.Path.cwd() / common_dir
            common_dir = common_dir.resolve()
            anchor = common_dir if common_dir.name != ".git" else common_dir.parent
            return anchor / "audit" / "lens-coverage.jsonl"
    except OSError:
        pass  # git not installed/found -- fall through to the loud-warning CWD-relative fallback below
    sys.stderr.write(
        "WARNING: verdict.py could not resolve a git-common-dir (not inside a git repo, or git not found) "
        "-- falling back to a CWD-relative ./audit/lens-coverage.jsonl, which will NOT be shared across "
        "other worktrees/CWDs. Set SM_LENS_COVERAGE_LEDGER to a shared path for a durable ledger.\n")
    return pathlib.Path("audit") / "lens-coverage.jsonl"


def get_ledger_path():
    """Get ledger path: SM_LENS_COVERAGE_LEDGER env var if set, else a git-common-dir-anchored default
    (see _default_lens_ledger_path) so the ledger always resolves to the correct repo root regardless of
    the caller's ambient cwd."""
    override = os.environ.get("SM_LENS_COVERAGE_LEDGER")
    if override:
        return pathlib.Path(override)
    return _default_lens_ledger_path()


def _top_objects(text):
    """Yield DEPTH-0 balanced {...} spans only (ignoring braces inside JSON strings)."""
    depth = 0; start = None; in_str = False; esc = False
    for i, c in enumerate(text):
        if in_str:
            if esc: esc = False
            elif c == "\\": esc = True
            elif c == '"': in_str = False
            continue
        if c == '"': in_str = True
        elif c == "{":
            if depth == 0: start = i
            depth += 1
        elif c == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                yield text[start:i + 1]


def _valid_verdicts(text):
    out = []
    for span in _top_objects(text):
        try:
            o = json.loads(span)
        except ValueError:
            continue
        if isinstance(o, dict) and o.get("verdict") in VALID:
            out.append(o["verdict"])
    return out


def _finding_has_location(finding):
    """True if finding contains [NOLOC] or a real file:line token (e.g. file.py:42 or file.py:42,99).
    Two structural exclusions rule out colon-number patterns that aren't real code locations,
    without enumerating specific non-file strings (this repo's own 'generalize, don't enumerate'
    lesson from the fix-plan-committee-tool-call task):
      - A candidate starting with '//' is a URL's host:port, not a path (e.g. https://x:443 --
        the [^\\s:]+ group stops at the scheme's own colon, so the actual match starts at the
        '//' that follows -- verified empirically, every such match starts with '//', which no
        real relative file path ever does).
      - A candidate with no letters at all is a bare number pattern, not a path (e.g. a timestamp
        '10:30' or a ratio '16:9' -- no real file path is purely numeric). The letter check is
        Unicode-aware (str.isalpha(), not an ASCII-only [A-Za-z] regex), so a real relative file
        with a non-ASCII name (e.g. 'λ.py:12') still correctly counts as a location.
    Accepted, deliberately unclosed gap: a domain/email-shaped string with letters and a port
    (e.g. 'user@example.com:25') still passes this shape-only heuristic. This function checks
    output SHAPE, not semantics, and is a quality heuristic on top of human supervisor review,
    not a security boundary -- closing every conceivable non-file colon-number string requires
    real semantic understanding this stdlib regex heuristic cannot have. A finding can still have
    a later, real file:line match after an excluded candidate and count as valid (the loop checks
    every candidate, not just the first)."""
    if "[NOLOC]" in finding:
        return True
    for m in re.finditer(r'[^\s:]+:\d+(?:,\d+)*', finding):
        path = m.group(0)
        if path.startswith("//"):
            continue  # URL host:port
        if not any(c.isalpha() for c in path):
            continue  # purely numeric (timestamp, ratio, etc.), not a path
        return True
    return False


def _extract_envelope_with_verdict(text, verdict_word):
    """Find and return the envelope dict that contains verdict_word."""
    for pattern in (r"```json\s*\n(.*?)```", r"```\s*\n(.*?)```"):
        blocks = re.findall(pattern, text, re.DOTALL)
        for block in reversed(blocks):  # last block first
            # Find objects in reverse order within block (last-wins)
            objects = list(_top_objects(block))
            for span in reversed(objects):  # REVERSE order within block
                try:
                    o = json.loads(span)
                    if isinstance(o, dict) and o.get("verdict") == verdict_word:
                        return o
                except ValueError:
                    continue
    # Fallback to top-level objects
    objects = list(_top_objects(text))
    for span in reversed(objects):  # REVERSE order here too
        try:
            o = json.loads(span)
            if isinstance(o, dict) and o.get("verdict") == verdict_word:
                return o
        except ValueError:
            continue
    return None


@contextlib.contextmanager
def _ledger_lock():
    """Same fcntl idiom as hold.py's _ledger_lock(): serialize concurrent mutations."""
    if fcntl is None:
        yield; return
    ledger_path = get_ledger_path()
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(ledger_path) + ".lock", "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


class LensEventError(Exception):
    pass


def _load_team_events():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "secondmate_team_events", pathlib.Path(__file__).resolve().parent / "team-events.py")
    te = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(te)
    return te


def _validate_mode():
    """Invalid SM_TEAM_MODE aborts (exit 2) up front, whether or not lens coverage is recorded."""
    try:
        return _load_team_events().team_mode()
    except Exception as e:
        sys.stderr.write(f"error: {e}\n")
        sys.exit(2)


def _record_lens_coverage(requested, covered, missing, verdict):
    """Append one JSON line to audit/lens-coverage.jsonl -- or, under SM_TEAM_MODE=1, write one new
    immutable event audit/events/lens-coverage/<unique-id>.json (no aggregate write; an invalid
    SM_TEAM_MODE value aborts with exit 2 instead of silently using the legacy ledger)."""
    try:
        te = _load_team_events()
        team = te.team_mode()
    except Exception as e:
        sys.stderr.write(f"error: {e}\n")
        sys.exit(2)
    if team:
        try:
            p = te.write_event("lens-coverage", {"timestamp": time.time(), "requested": requested,
                                                 "covered": covered, "missing": missing, "verdict": verdict})
            sys.stderr.write(f"lens-coverage event: {p}\n")
        except Exception as e:
            # team-mode event failure is FATAL: never let the caller see a passing verdict with the
            # coverage evidence lost
            raise LensEventError(f"team-mode lens-coverage event write failed: {e}")
        return
    try:
        with _ledger_lock():
            ledger_path = get_ledger_path()
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({
                "timestamp": time.time(),
                "requested": requested,
                "covered": covered,
                "missing": missing,
                "verdict": verdict
            }) + "\n"
            # ONE os.write of the whole line on an O_APPEND fd (never two writes: json + newline)
            fd = os.open(str(ledger_path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                data = line.encode("utf-8")
                while data:
                    data = data[os.write(fd, data):]
            finally:
                os.close(fd)
    except Exception as e:
        sys.stderr.write(f"warning: ledger write failed: {e}\n")
        # A ledger-write failure itself is a loud stderr WARNING, never a silent loss
        # Matching merge-ledger.jsonl's own documented precedent exactly


MAX_OWNER_DECISIONS = 20
MAX_OWNER_DECISION_CHARS = 500
SEVERITY_RANK = {"low": 1, "minor": 1, "medium": 2, "moderate": 2, "important": 3, "high": 3, "critical": 4}


def _norm_quote_ws(text):
    """Normalize horizontal whitespace per line while preserving \\x00 hunk/side sentinels."""
    if not isinstance(text, str):
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = []
    for seg in text.split("\x00"):
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in seg.split("\n")]
        lines = [ln for ln in lines if ln]
        parts.append("\n".join(lines))
    return "\x00".join(parts)


class QuoteGrounder:
    """Roast-style per-side ('old' vs 'new') \\x00-sentinel diff & target-blob quote grounder.

    Prevents confabulated quotes that stitch non-adjacent diff hunks together, interleave '-' and '+'
    lines that never coexisted, or cite code from a different file than claimed.
    """

    def __init__(self, diff_text="", blobs=None, repo=None, head_tree=None):
        self.old_by_file = {}
        self.new_by_file = {}
        self.blob_by_file = {}
        self.repo = repo
        self.head_tree = head_tree
        if isinstance(blobs, dict):
            for p, content in blobs.items():
                if isinstance(p, str) and isinstance(content, str):
                    self.blob_by_file[self._norm_repo_path(p)] = _norm_quote_ws(content.replace("\x00", ""))
        if diff_text:
            self._parse_diff(diff_text)

    @staticmethod
    def _norm_repo_path(path):
        p = str(path or "").strip()
        while p.startswith("./"):
            p = p[2:]
        return posixpath.normpath(p) if p else ""

    @staticmethod
    def _norm_diff_hdr_path(path):
        p = str(path or "").strip()
        if p.startswith(("a/", "b/")):
            p = p[2:]
        while p.startswith("./"):
            p = p[2:]
        return posixpath.normpath(p) if p else ""

    @staticmethod
    def _unquote_diff_hdr(raw_val):
        s = str(raw_val or "").strip("\r\n").lstrip(" ")
        if s.startswith('"'):
            out = bytearray()
            i = 1
            while i < len(s):
                ch = s[i]
                if ch == '"':
                    break
                if ch == "\\" and i + 1 < len(s):
                    nxt = s[i + 1]
                    if "0" <= nxt <= "7" and i + 3 < len(s) and all("0" <= c <= "7" for c in s[i + 1 : i + 4]):
                        out.append(int(s[i + 1 : i + 4], 8))
                        i += 4
                        continue
                    esc_map = {"n": ord("\n"), "t": ord("\t"), "r": ord("\r"), "\\": ord("\\"), '"': ord('"')}
                    if nxt in esc_map:
                        out.append(esc_map[nxt])
                        i += 2
                        continue
                out.extend(ch.encode("utf-8"))
                i += 1
            s = out.decode("utf-8", "replace")
        else:
            s = s.split("\t", 1)[0]
        if s == "/dev/null":
            return ""
        return QuoteGrounder._norm_diff_hdr_path(s)

    def _parse_diff(self, diff_text):
        import posixpath as _pp
        cur_old_path = ""
        cur_new_path = ""
        old_hunks = {}
        new_hunks = {}
        cur_old = None
        cur_new = None
        rem_left = 0
        add_left = 0
        hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

        def flush_hunk():
            nonlocal cur_old, cur_new, rem_left, add_left
            if cur_old is not None and cur_old_path:
                old_hunks.setdefault(cur_old_path, []).append("\n".join(cur_old))
            if cur_new is not None and cur_new_path:
                new_hunks.setdefault(cur_new_path, []).append("\n".join(cur_new))
            cur_old = None
            cur_new = None
            rem_left = 0
            add_left = 0

        for raw in diff_text.replace("\r\n", "\n").split("\n"):
            if cur_old is not None and cur_new is not None and (rem_left > 0 or add_left > 0):
                if raw.startswith("-") and rem_left > 0:
                    cur_old.append(raw[1:].replace("\x00", ""))
                    rem_left -= 1
                    continue
                if raw.startswith("+") and add_left > 0:
                    cur_new.append(raw[1:].replace("\x00", ""))
                    add_left -= 1
                    continue
                if raw.startswith(" ") and rem_left > 0 and add_left > 0:
                    clean = raw[1:].replace("\x00", "")
                    cur_old.append(clean)
                    cur_new.append(clean)
                    rem_left -= 1
                    add_left -= 1
                    continue
                if raw.startswith("\\"):
                    continue
                flush_hunk()

            if raw.startswith("diff --git "):
                flush_hunk()
                m = re.match(r'^diff --git ("a/.+?"|a/.+?) ("b/.+?"|b/.+)$', raw)
                if m:
                    cur_old_path = self._unquote_diff_hdr(m.group(1))
                    cur_new_path = self._unquote_diff_hdr(m.group(2))
                else:
                    cur_old_path = cur_new_path = ""
            elif raw.startswith("--- "):
                p_old = self._unquote_diff_hdr(raw[4:])
                if p_old:
                    cur_old_path = p_old
            elif raw.startswith("+++ "):
                p_new = self._unquote_diff_hdr(raw[4:])
                if p_new:
                    cur_new_path = p_new
            elif raw.startswith("@@ "):
                flush_hunk()
                hm = hunk_re.match(raw)
                cur_old = []
                cur_new = []
                if hm:
                    rem_left = int(hm.group(2)) if hm.group(2) is not None else 1
                    add_left = int(hm.group(4)) if hm.group(4) is not None else 1
                else:
                    rem_left = 10**9
                    add_left = 10**9
        flush_hunk()

        for p, hlist in old_hunks.items():
            self.old_by_file[p] = _norm_quote_ws("\x00".join(hlist))
        for p, hlist in new_hunks.items():
            self.new_by_file[p] = _norm_quote_ws("\x00".join(hlist))

    def _load_git_blob(self, norm_p):
        if norm_p in self.blob_by_file:
            return self.blob_by_file[norm_p]
        if not (self.repo and self.head_tree and norm_p and ".." not in norm_p.split("/")):
            return ""
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                 "cat-file", "blob", f"{self.head_tree}:{norm_p}"],
                capture_output=True,
                timeout=10,
            )
            if proc.returncode == 0 and len(proc.stdout) <= 1024 * 1024 and b"\x00" not in proc.stdout:
                norm_blob = _norm_quote_ws(proc.stdout.decode("utf-8", "replace"))
                self.blob_by_file[norm_p] = norm_blob
                return norm_blob
        except (OSError, subprocess.SubprocessError):
            pass
        return ""

    def verify_quote(self, code_quote, path=None, allow_old=True):
        if not isinstance(code_quote, str) or "\x00" in code_quote or not code_quote.strip():
            return {"grounded": False, "matched_in": None, "reason": "empty_or_nul_quote"}
        needle = _norm_quote_ws(code_quote)
        if not needle:
            return {"grounded": False, "matched_in": None, "reason": "whitespace_only_quote"}

        if path is not None:
            norm_p = self._norm_repo_path(path)
            if not norm_p or norm_p == "." or norm_p.startswith(("/", "../")) or "/../" in f"/{norm_p}/":
                return {"grounded": False, "matched_in": None, "reason": "invalid_target_path"}
            new_s = self.new_by_file.get(norm_p, "")
            if new_s and needle in new_s:
                return {"grounded": True, "matched_in": "new_diff", "path": norm_p, "reason": "ok"}
            if allow_old:
                old_s = self.old_by_file.get(norm_p, "")
                if old_s and needle in old_s:
                    return {"grounded": True, "matched_in": "old_diff", "path": norm_p, "reason": "ok"}
            blob_s = self._load_git_blob(norm_p)
            if blob_s and needle in blob_s:
                return {"grounded": True, "matched_in": "blob", "path": norm_p, "reason": "ok"}
            return {"grounded": False, "matched_in": None, "path": norm_p, "reason": "quote_not_in_diff_side_or_blob"}

        for p, new_s in self.new_by_file.items():
            if needle in new_s:
                return {"grounded": True, "matched_in": "new_diff", "path": p, "reason": "ok"}
        if allow_old:
            for p, old_s in self.old_by_file.items():
                if needle in old_s:
                    return {"grounded": True, "matched_in": "old_diff", "path": p, "reason": "ok"}
        for p, blob_s in self.blob_by_file.items():
            if needle in blob_s:
                return {"grounded": True, "matched_in": "blob", "path": p, "reason": "ok"}
        return {"grounded": False, "matched_in": None, "reason": "quote_not_found"}


def _extract_first_location_path(text):
    """Extract the repo-relative file path from the first valid file:line token in text."""
    if not isinstance(text, str):
        return ""
    for m in re.finditer(r"(?<![A-Za-z0-9_://])([^\s:`\"'<>()\[\]{}]+):(\d+)", text):
        cand = m.group(1).lstrip("`\"'([")
        if any(ch.isalpha() for ch in cand) and "://" not in cand and not cand.startswith("http"):
            return cand
    return ""


def adjudicate_refutation(finding, verification, grounder=None):
    """Cross-family anti-handwaving refutation rule (Roast verify.go fail-open contract):
    - Rejects any 'refuted' status or severity downgrade that lacks concrete file:line grounding
      (never [NOLOC]) or fails QuoteGrounder against current code (new_diff or HEAD blob, NEVER deleted old_diff).
    - Rejects verifier severity upgrades (schema-forbidden).
    - Converts rejected refutations to status='insufficient_context' (undecided=True, keep_blocking=True)
      so budget exhaustion or handwaving NEVER silently drops a bug!"""
    orig_sev = str((finding.get("severity") if isinstance(finding, dict) else None) or "high").lower()
    if not isinstance(verification, dict):
        return {"status": "insufficient_context", "undecided": True, "keep_blocking": True, "reason": "malformed_verification"}

    status = str(verification.get("status") or "").strip().lower()
    grounding = str(verification.get("grounding") or "").strip()
    code_quote = verification.get("code_quote")
    explicit_path = verification.get("path") or (finding.get("path") if isinstance(finding, dict) else None)
    bound_path = explicit_path or _extract_first_location_path(grounding)
    recal = verification.get("recalibrated_severity")

    if recal is not None:
        new_rank = SEVERITY_RANK.get(str(recal).strip().lower(), 99)
        old_rank = SEVERITY_RANK.get(orig_sev, 3)
        if new_rank > old_rank:
            return {
                "status": "insufficient_context",
                "undecided": True,
                "keep_blocking": True,
                "reason": "severity_upgrade_forbidden",
            }

    is_downgrade = recal is not None and SEVERITY_RANK.get(str(recal).strip().lower(), 3) < SEVERITY_RANK.get(orig_sev, 3)
    if status == "refuted" or is_downgrade:
        if not grounding or "[NOLOC]" in grounding or not _finding_has_location(grounding):
            return {
                "status": "insufficient_context",
                "undecided": True,
                "keep_blocking": True,
                "reason": "empty_or_unlocated_refutation_grounding",
            }
        if grounder is not None:
            if not bound_path:
                return {
                    "status": "insufficient_context",
                    "undecided": True,
                    "keep_blocking": True,
                    "reason": "missing_target_path_for_refutation",
                }
            if not isinstance(code_quote, str) or not code_quote.strip():
                return {
                    "status": "insufficient_context",
                    "undecided": True,
                    "keep_blocking": True,
                    "reason": "missing_code_quote_for_grounded_refutation",
                }
            qres = grounder.verify_quote(code_quote, path=bound_path, allow_old=False)
            if not qres.get("grounded"):
                return {
                    "status": "insufficient_context",
                    "undecided": True,
                    "keep_blocking": True,
                    "reason": f"ungrounded_refutation_quote:{qres.get('reason')}",
                }
        return {
            "status": status or "recalibrated",
            "undecided": False,
            "keep_blocking": status != "refuted",
            "reason": "verified_with_grounding",
        }

    if status == "confirmed":
        return {"status": "confirmed", "undecided": False, "keep_blocking": True, "reason": "confirmed"}
    return {"status": "insufficient_context", "undecided": True, "keep_blocking": True, "reason": "undecided_keep_open"}


def _valid_single_line_text(item, max_chars=MAX_OWNER_DECISION_CHARS):
    if not isinstance(item, str):
        return False
    if not item.strip() or len(item) > max_chars or "```" in item:
        return False
    for ch in item:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or (0x80 <= code <= 0x9F) or ch in ("\u2028", "\u2029") or ("\ud800" <= ch <= "\udfff"):
            return False
    return True


def _validate_envelope_fields(verdict_word, envelope):
    """Validate envelope fields consistently across fenced and bare JSON paths."""
    if envelope is not None:
        # Incomplete / budget-cutoff / forceFinish runs must NEVER pass silently!
        if (
            envelope.get("incomplete") is True
            or envelope.get("stopped_at_limit") is True
            or envelope.get("assessment") == "INCOMPLETE_NO_SUBMISSION"
        ):
            if verdict_word == "pass":
                return False
    if envelope is not None and "refutations" in envelope:
        refs = envelope.get("refutations")
        if not isinstance(refs, list) or not all(isinstance(r, dict) for r in refs):
            return False
    if envelope is not None and "owner_decisions" in envelope:
        od = envelope.get("owner_decisions")
        if not isinstance(od, list) or len(od) > MAX_OWNER_DECISIONS:
            return False
        for item in od:
            if not _valid_single_line_text(item) or not _finding_has_location(item):
                return False
    if verdict_word == "fail":
        if not envelope:
            return False
        findings = envelope.get("findings", [])
        if not isinstance(findings, list) or not findings:
            return False
        for finding in findings:
            if not isinstance(finding, str) or not _finding_has_location(finding):
                return False
    return True


def read_verdict_with_envelope(text):
    """Read verdict from text, validating findings for fail verdicts and optional owner_decisions.
    Returns (verdict_word, exit_code, envelope_or_none)."""
    # The checker is instructed to END with a fenced ```json envelope as its FINAL output, so the real
    # verdict is the LAST json-fenced block; example envelopes quoted earlier in the findings are ignored
    # (finding #3: a `{"verdict":"pass"}` example inside a finding must not be mistaken for the verdict).
    for pattern in (r"```json\s*\n(.*?)```", r"```\s*\n(.*?)```"):
        blocks = re.findall(pattern, text, re.DOTALL)
        for block in reversed(blocks):                 # last matching block wins
            vs = _valid_verdicts(block)
            if vs:
                if len(set(vs)) > 1:                    # one block, conflicting verdicts -> fail closed
                    return "ambiguous", EXIT["ambiguous"], None
                verdict_word = vs[-1]
                envelope = _extract_envelope_with_verdict(text, verdict_word)
                if not _validate_envelope_fields(verdict_word, envelope):
                    return "ambiguous", EXIT["ambiguous"], envelope
                return verdict_word, EXIT[verdict_word], envelope
    # no fenced block at all: fall back to top-level objects; conflicting bare verdicts fail closed
    vs = _valid_verdicts(text)
    if not vs:
        return "malformed", EXIT["malformed"], None
    if len(set(vs)) > 1:
        return "ambiguous", EXIT["ambiguous"], None
    verdict_word = vs[-1]
    envelope = _extract_envelope_with_verdict(text, verdict_word)
    if not _validate_envelope_fields(verdict_word, envelope):
        return "ambiguous", EXIT["ambiguous"], envelope
    return verdict_word, EXIT[verdict_word], envelope


def read_verdict(text):
    """Read verdict from text, validating findings for fail verdicts."""
    return read_verdict_with_envelope(text)[0]


def check_lens_coverage(requested_lenses, envelope):
    """Check that every requested lens appears in envelope's lens_coverage.
    Returns (missing_lenses, covered_lenses)."""
    if not envelope:
        return requested_lenses, []  # all missing
    lens_coverage = envelope.get("lens_coverage", {})
    if not isinstance(lens_coverage, dict):
        return requested_lenses, []  # invalid format, treat as all missing
    covered = []
    missing = []
    for lens in requested_lenses:
        if lens_coverage.get(lens) is True:  # must be the literal boolean True, not merely truthy
            covered.append(lens)
        else:
            missing.append(lens)
    return missing, covered


def main(argv):
    parser = argparse.ArgumentParser(description="Extract verdict from checker output")
    parser.add_argument("file", nargs="?", help="checker output file (default: stdin)")
    parser.add_argument("--lenses", help="comma-separated list of lens names to require coverage for")
    parser.add_argument("--owner-decisions", action="store_true", help="print extracted owner_decisions JSON array to stdout")
    parser.add_argument("--ground-diff", help="optional unified diff file to verify finding/refutation code quotes against")
    parser.add_argument("--ground-repo", help="optional git repo for target blob quote fallback")
    parser.add_argument("--ground-tree", help="optional git tree/commit ref for target blob quote fallback")
    args = parser.parse_args(argv)
    
    if argv and argv[0] == "selfcheck":
        # Run selfcheck tests
        sys.modules["os"].environ["SM_TEAM_MODE"] = "0"  # hermetic: selfcheck sets its OWN valid mode (children inherit)
        def rv(text):
            return read_verdict_with_envelope(text)[:2]  # just (word, code)
        
        # First test: failing verdict with invalid finding "a" should be ambiguous
        assert rv('x\n```json\n{"verdict":"fail","findings":["a"],"diagnostic":""}\n```\ny') == ("ambiguous", 2)  # invalid finding
        # Valid finding with file:line should pass
        assert rv('x\n```json\n{"verdict":"fail","findings":["bin/doctor.sh:322,419 fresh HOME without .pi/agent makes both Bedrock atomic writes fail [CONFIRMED]"],"diagnostic":""}\n```\ny') == ("fail", 1)
        # [NOLOC] escape hatch should work
        assert rv('x\n```json\n{"verdict":"fail","findings":["[NOLOC] process design defect with no single fixed line"],"diagnostic":""}\n```\ny') == ("fail", 1)
        # A URL with a port (host:port) must NOT count as a file:line location
        assert rv('x\n```json\n{"verdict":"fail","findings":["https://bugs.example:443"],"diagnostic":""}\n```\ny') == ("ambiguous", 2)
        # ...but a finding with a URL AND a real file:line reference still passes
        assert rv('x\n```json\n{"verdict":"fail","findings":["see https://bugs.example:443 and bin/doctor.sh:12"],"diagnostic":""}\n```\ny') == ("fail", 1)
        # A bare timestamp (purely numeric colon-pattern) must NOT count as a file:line location
        assert rv('x\n```json\n{"verdict":"fail","findings":["observed at 10:30 UTC"],"diagnostic":""}\n```\ny') == ("ambiguous", 2)
        # A bare ratio (purely numeric colon-pattern) must NOT count as a file:line location
        assert rv('x\n```json\n{"verdict":"fail","findings":["aspect ratio 16:9 is wrong"],"diagnostic":""}\n```\ny') == ("ambiguous", 2)
        # ...but a finding with a timestamp AND a real file:line reference still passes
        assert rv('x\n```json\n{"verdict":"fail","findings":["at 10:30 see bin/doctor.sh:12"],"diagnostic":""}\n```\ny') == ("fail", 1)
        # A real file whose path contains ONLY non-ASCII letters must still count as a location --
        # the letter check is Unicode-aware (str.isalpha()), not an ASCII-only [A-Za-z] regex. Using
        # any ASCII letter (e.g. a ".py" extension) in this fixture would pass even the OLD, buggy
        # ASCII-only check and silently fail to test the thing this assertion exists to guard.
        assert rv('x\n```json\n{"verdict":"fail","findings":["λ:12 real bug"],"diagnostic":""}\n```\ny') == ("fail", 1)
        # Empty findings on fail should be ambiguous
        assert rv('finding: `{"verdict":"pass"}` example\n```json\n{"verdict":"fail","findings":[]}\n```') == ("ambiguous", 2)  # empty findings on fail
        # Non-string finding should be ambiguous
        assert rv('x\n```json\n{"verdict":"fail","findings":[123],"diagnostic":""}\n```\ny') == ("ambiguous", 2)  # non-string finding
        assert rv('```json\n{"verdict":"pass"}\n```') == ("pass", 0)
        assert rv('no json at all') == ("malformed", 2)
        assert rv('{"verdict":"bogus"}') == ("malformed", 2)
        assert rv('{"report":{"verdict":"pass"}}')[1] == 2                        # #8 nested, not an envelope
        # last json block wins test updated: fail without findings is invalid -> ambiguous
        assert rv('```json\n{"verdict":"pass"}\n```\n```json\n{"verdict":"fail"}\n```') == ("ambiguous", 2)  # fail invalid, ambiguous
        assert rv('{"verdict":"fail"} bare {"verdict":"pass"}') == ("ambiguous", 2)  # no fence + conflict -> fail closed
        assert rv('prose "{not json}" then\n```json\n{"verdict":"pass"}\n```') == ("pass", 0)  # braces in strings
        # Optional additive owner_decisions: valid list of located single-line strings passes on both pass and fail
        od_pass = '```json\n{"verdict":"pass","findings":[],"owner_decisions":["src/shipping.py:14 spec silent on boundary == 50.00"]}\n```'
        vw_od, cd_od, env_od = read_verdict_with_envelope(od_pass)
        assert (vw_od, cd_od) == ("pass", 0) and env_od["owner_decisions"] == ["src/shipping.py:14 spec silent on boundary == 50.00"]
        assert rv('```json\n{"verdict":"pass","findings":[],"owner_decisions":["[NOLOC] spec silent on retry cap"]}\n```') == ("pass", 0)
        # Invalid owner_decisions (non-list, non-string, unlocated, newline/control chars, Unicode line sep, padded >500, backticks) fails closed -> ambiguous
        assert rv('```json\n{"verdict":"pass","findings":[],"owner_decisions":"not-a-list"}\n```') == ("ambiguous", 2)
        assert rv('```json\n{"verdict":"pass","findings":[],"owner_decisions":[123]}\n```') == ("ambiguous", 2)
        assert rv('```json\n{"verdict":"pass","findings":[],"owner_decisions":["unlocated decision text"]}\n```') == ("ambiguous", 2)
        assert rv('```json\n{"verdict":"pass","findings":[],"owner_decisions":["src/a.py:1 line1\\nline2"]}\n```') == ("ambiguous", 2)
        assert rv('```json\n{"verdict":"pass","findings":[],"owner_decisions":["src/a.py:1 line1\\u2028line2"]}\n```') == ("ambiguous", 2)
        assert rv('```json\n{"verdict":"pass","findings":[],"owner_decisions":["' + (" " * 50) + "src/a.py:1 " + ("x" * 460) + '"]}\n```') == ("ambiguous", 2)
        assert rv('{"verdict":"pass","findings":[],"owner_decisions":["src/a.py:1 ```"]}') == ("ambiguous", 2)
        assert rv('{"verdict":"pass","findings":[],"owner_decisions":"bad-bare"}') == ("ambiguous", 2)
        
        # Test lens coverage
        text_with_lens = '''Some prose.
```json
{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"redteam":true,"qa":true}}
```'''
        verdict_word, code, envelope = read_verdict_with_envelope(text_with_lens)
        assert verdict_word == "pass" and code == 0
        assert envelope is not None
        # Check lens coverage function
        missing, covered = check_lens_coverage(["redteam", "qa"], envelope)
        assert missing == [] and set(covered) == {"redteam", "qa"}
        missing, covered = check_lens_coverage(["redteam", "qa", "missing"], envelope)
        assert missing == ["missing"] and set(covered) == {"redteam", "qa"}
        
        # Test missing lens coverage
        text_missing = '''Some prose.
```json
{"verdict":"pass","findings":[],"diagnostic":""}
```'''
        verdict_word2, code2, envelope2 = read_verdict_with_envelope(text_missing)
        missing2, covered2 = check_lens_coverage(["redteam"], envelope2)
        assert missing2 == ["redteam"] and covered2 == []
        
        # Test last-wins semantics within a single block (Finding 1)
        text_two_pass = '''Some prose.
```json
{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"qa/coverage":true}}
{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{}}
```'''
        verdict_word3, code3, envelope3 = read_verdict_with_envelope(text_two_pass)
        assert verdict_word3 == "pass" and code3 == 0
        # Last object within block should win, which has empty lens_coverage
        missing3, covered3 = check_lens_coverage(["qa/coverage"], envelope3)
        assert missing3 == ["qa/coverage"] and covered3 == []
        
        import subprocess
        import tempfile
        import os
        
        # Create temp file for this subprocess
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as tmp:
            tmp_path = tmp.name
        
        result = subprocess.run(
            [sys.executable, __file__, "--lenses", "qa/coverage"],
            input=text_two_pass.encode(),
            capture_output=True,
            text=False,
            env={**os.environ, "SM_LENS_COVERAGE_LEDGER": tmp_path}
        )
        assert result.returncode == 2  # ambiguous due to missing lens
        
        # Clean up temp file
        os.remove(tmp_path)
        lock_path = tmp_path + ".lock"
        if os.path.exists(lock_path):
            os.remove(lock_path)
        
        # Test lens coverage with non-boolean truthy value (must NOT count as covered)
        text_nonbool = '''Some prose.
```json
{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"qa/coverage":"not exercised"}}
```'''
        verdict_word4, code4, envelope4 = read_verdict_with_envelope(text_nonbool)
        assert verdict_word4 == "pass" and code4 == 0
        missing4, covered4 = check_lens_coverage(["qa/coverage"], envelope4)
        assert missing4 == ["qa/coverage"] and covered4 == []  # string "not exercised" is NOT True
        
        # Test with boolean false (must NOT count as covered)
        text_false = '''Some prose.
```json
{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"qa/coverage":false}}
```'''
        verdict_word5, code5, envelope5 = read_verdict_with_envelope(text_false)
        assert verdict_word5 == "pass" and code5 == 0
        missing5, covered5 = check_lens_coverage(["qa/coverage"], envelope5)
        assert missing5 == ["qa/coverage"] and covered5 == []  # false is not True
        
        # Test ledger file-write behavior
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as tmp:
            tmp_path = tmp.name
        
        # Override ledger path via environment variable (matching hold.py/claim-ledger.py convention)
        import os
        saved_env = os.environ.get("SM_LENS_COVERAGE_LEDGER")
        os.environ["SM_LENS_COVERAGE_LEDGER"] = tmp_path
        try:
            # Call main with --lenses to trigger ledger write
            # We'll simulate a subprocess call to test real code path
            import subprocess
            text_for_ledger = '''Some prose.
```json
{"verdict":"fail","findings":["bin/doctor.sh:322,419 something"],"diagnostic":"","lens_coverage":{"redteam":true}}
```'''
            result = subprocess.run(
                [sys.executable, __file__, "--lenses", "redteam"],
                input=text_for_ledger.encode(),
                capture_output=True,
                text=False
            )
            assert result.returncode == 1  # fail verdict
            
            # Read back the ledger file
            with open(tmp_path) as f:
                lines = f.readlines()
                assert len(lines) == 1
                record = json.loads(lines[0])
                assert record["requested"] == ["redteam"]
                assert record["covered"] == ["redteam"]
                assert record["missing"] == []
                assert record["verdict"] == "fail"
                assert "timestamp" in record
                
            # Test with missing lens
            text_missing_lens = '''Some prose.
```json
{"verdict":"pass","findings":[],"diagnostic":"","lens_coverage":{"redteam":true}}
```'''
            result2 = subprocess.run(
                [sys.executable, __file__, "--lenses", "redteam,qa"],
                input=text_missing_lens.encode(),
                capture_output=True,
                text=False
            )
            assert result2.returncode == 2  # ambiguous due to missing lens
            
            with open(tmp_path) as f:
                lines = f.readlines()
                assert len(lines) == 2
                record2 = json.loads(lines[1])
                assert record2["requested"] == ["redteam", "qa"]
                assert record2["covered"] == ["redteam"]
                assert record2["missing"] == ["qa"]
                assert record2["verdict"] == "pass"
                
        finally:
            # Clean up
            if saved_env is None:
                os.environ.pop("SM_LENS_COVERAGE_LEDGER", None)
            else:
                os.environ["SM_LENS_COVERAGE_LEDGER"] = saved_env
            import os as os_module
            if os_module.path.exists(tmp_path):
                os_module.remove(tmp_path)
            lock_path = tmp_path + ".lock"
            if os_module.path.exists(lock_path):
                os_module.remove(lock_path)
        
        # Test --lenses '' (empty string) still records ledger entry
        with tempfile.NamedTemporaryFile(mode="w", delete=False) as tmp_empty:
            tmp_empty_path = tmp_empty.name
        
        os.environ["SM_LENS_COVERAGE_LEDGER"] = tmp_empty_path
        try:
            result_empty = subprocess.run(
                [sys.executable, __file__, "--lenses", ""],
                input=text_with_lens.encode(),
                capture_output=True,
                text=False
            )
            assert result_empty.returncode == 0  # should still pass
            
            # Ledger should have one record with requested: []
            with open(tmp_empty_path) as f:
                lines = f.readlines()
                assert len(lines) == 1
                record_empty = json.loads(lines[0])
                assert record_empty["requested"] == []
                assert record_empty["covered"] == []
                assert record_empty["missing"] == []
                assert record_empty["verdict"] == "pass"
        finally:
            os.environ.pop("SM_LENS_COVERAGE_LEDGER", None)
            if os_module.path.exists(tmp_empty_path):
                os_module.remove(tmp_empty_path)
            lock_path = tmp_empty_path + ".lock"
            if os_module.path.exists(lock_path):
                os_module.remove(lock_path)
        
        
        # Parallel writers: 12 real processes calling the real _record_lens_coverage against one ledger -> every
        # line present, whole, valid JSON, distinct (whole-line O_APPEND write under the ledger lock).
        import subprocess as _sp, tempfile as _tf, shutil as _sh
        par_dir = _tf.mkdtemp(prefix="verdict-par-")
        par_ledger = os.path.join(par_dir, "par.jsonl")
        par_code = ("import importlib.util, sys\n"
                    "s = importlib.util.spec_from_file_location('v', sys.argv[1]); m = importlib.util.module_from_spec(s); s.loader.exec_module(m)\n"
                    "m._record_lens_coverage(['lens-' + sys.argv[2]], [], ['lens-' + sys.argv[2]], 'pass')\n")
        try:
            par_procs = [_sp.Popen([sys.executable, "-c", par_code, __file__, str(i)], stderr=_sp.PIPE,
                                   env={**os.environ, "SM_LENS_COVERAGE_LEDGER": par_ledger}) for i in range(12)]
            for pr in par_procs:
                assert pr.wait() == 0, pr.stderr.read()
            par_lines = open(par_ledger).read().split("\n")
            assert par_lines.pop() == "", "ledger must end with a newline"
            assert sorted(json.loads(x)["requested"][0] for x in par_lines) == sorted(f"lens-{i}" for i in range(12)), par_lines
        finally:
            _sh.rmtree(par_dir, ignore_errors=True)

        # Test ledger-write failure path (warning but verdict unchanged)
        # Point to an unwritable parent directory
        import tempfile
        import os
        import subprocess
        
        # Test 1: Non-existent parent (should trigger warning but verdict unchanged)
        bad_path = "/nonexistent/parent/dir/ledger.jsonl"
        os.environ["SM_LENS_COVERAGE_LEDGER"] = bad_path
        try:
            result_fail = subprocess.run(
                [sys.executable, __file__, "--lenses", "redteam"],
                input=text_for_ledger.encode(),
                capture_output=True,
                text=False
            )
            # Should still return fail (verdict unchanged)
            assert result_fail.returncode == 1  # fail verdict
            # Should have warning in stderr
            stderr_text = result_fail.stderr.decode() if result_fail.stderr else ""
            assert "warning: ledger write failed" in stderr_text
        finally:
            os.environ.pop("SM_LENS_COVERAGE_LEDGER", None)

        # Test cwd-independence: the default ledger path must resolve to the SAME stable,
        # repo-anchored location whether called from this worktree or from the repo's primary
        # checkout -- not a bare relative string (this caused a real cross-worktree collision this
        # session: a checker round invoked from a pane whose actual shell cwd was the primary
        # checkout, not the intended worktree, wrote real ledger entries into the wrong location).
        assert str(get_ledger_path()) != "audit/lens-coverage.jsonl", (
            "ledger path is a bare relative string, not git-anchored")
        path_from_worktree = _default_lens_ledger_path()
        common_dir_out = subprocess.run(["git", "rev-parse", "--git-common-dir"],
                                         capture_output=True, text=True)
        common_dir = pathlib.Path(common_dir_out.stdout.strip())
        if not common_dir.is_absolute():
            common_dir = pathlib.Path.cwd() / common_dir
        common_dir = common_dir.resolve()
        primary_checkout = common_dir.parent if common_dir.name == ".git" else common_dir
        prev_cwd = os.getcwd()
        try:
            os.chdir(primary_checkout)
            path_from_primary = _default_lens_ledger_path()
        finally:
            os.chdir(prev_cwd)
        assert path_from_worktree == path_from_primary, (
            f"ledger path changed with cwd: {path_from_worktree} != {path_from_primary}")

        # Real CLI subprocess tests for --owner-decisions (non-empty, empty, and malformed)
        od_cli = subprocess.run(
            [sys.executable, __file__, "--owner-decisions"],
            input=b'prose\n```json\n{"verdict":"pass","findings":[],"owner_decisions":["src/a.py:1 spec silent on == 50.00"]}\n```\n',
            capture_output=True,
        )
        assert od_cli.returncode == 0 and json.loads(od_cli.stdout.decode()) == ["src/a.py:1 spec silent on == 50.00"], od_cli
        od_empty_cli = subprocess.run(
            [sys.executable, __file__, "--owner-decisions"],
            input=b'```json\n{"verdict":"pass","findings":[]}\n```\n',
            capture_output=True,
        )
        assert od_empty_cli.returncode == 0 and json.loads(od_empty_cli.stdout.decode()) == [], od_empty_cli
        od_bad_cli = subprocess.run(
            [sys.executable, __file__, "--owner-decisions"],
            input=b'```json\n{"verdict":"pass","findings":[],"owner_decisions":["unlocated"]}\n```\n',
            capture_output=True,
        )
        assert od_bad_cli.returncode == 2 and json.loads(od_bad_cli.stdout.decode()) == [], od_bad_cli

        # Wave 4: QuoteGrounder (\x00 per-side diff streams) + fail-open refutation + incomplete cutoff guard
        sample_diff = (
            "diff --git a/src/auth.py b/src/auth.py\n"
            "--- a/src/auth.py\n"
            "+++ b/src/auth.py\n"
            "@@ -10,3 +10,3 @@\n"
            " def check_user(u):\n"
            "-    return u.is_admin\n"
            "+    return bool(u and u.is_authenticated)\n"
            "     # end\n"
            "@@ -80,2 +80,2 @@\n"
            " def logout(u):\n"
            "+    u.clear()\n"
        )
        qg = QuoteGrounder(sample_diff)
        assert qg.verify_quote("def check_user(u):\n    return bool(u and u.is_authenticated)", path="src/auth.py")["grounded"] is True
        assert qg.verify_quote("def check_user(u):\n    return u.is_admin", path="src/auth.py")["matched_in"] == "old_diff"
        # Interleaved '-' and '+' lines never coexisted -> must NOT ground!
        assert qg.verify_quote("return u.is_admin\nreturn bool(u and u.is_authenticated)", path="src/auth.py")["grounded"] is False
        # Cross-hunk quote separated by \x00 sentinel -> must NOT ground!
        assert qg.verify_quote("# end\ndef logout(u):", path="src/auth.py")["grounded"] is False
        # Wrong file path -> must NOT ground!
        assert qg.verify_quote("def check_user(u):", path="src/other.py")["grounded"] is False

        # Empty-grounding or ungrounded refutation rejected fail-open (keeps finding blocking!)
        r_empty = adjudicate_refutation({"severity": "critical"}, {"status": "refuted", "grounding": ""}, grounder=qg)
        assert r_empty["status"] == "insufficient_context" and r_empty["keep_blocking"] is True
        r_bad_q = adjudicate_refutation(
            {"severity": "high", "path": "src/auth.py"},
            {"status": "refuted", "grounding": "src/auth.py:10", "code_quote": "fabricated_guard(u)"},
            grounder=qg,
        )
        assert r_bad_q["status"] == "insufficient_context" and r_bad_q["keep_blocking"] is True
        r_good_ref = adjudicate_refutation(
            {"severity": "high", "path": "src/auth.py"},
            {"status": "refuted", "grounding": "refuted by guard at src/auth.py:11", "code_quote": "return bool(u and u.is_authenticated)"},
            grounder=qg,
        )
        assert r_good_ref["status"] == "refuted" and r_good_ref["keep_blocking"] is False

        # Incomplete submission cutoff must NEVER pass
        assert rv('```json\n{"verdict":"pass","findings":[],"assessment":"INCOMPLETE_NO_SUBMISSION"}\n```') == ("ambiguous", 2)
        assert rv('```json\n{"verdict":"fail","findings":["src/auth.py:11 salvaged bug [CONFIRMED]"],"incomplete":true}\n```') == ("fail", 1)

        print("ok")
        return
    
    # Normal operation
    _validate_mode()  # before reading input or deciding anything
    text = open(args.file).read() if args.file else sys.stdin.read()
    verdict_word, exit_code, envelope = read_verdict_with_envelope(text)
    
    requested_lenses = []
    if args.lenses is not None:
        # args.lenses could be empty string if flag passed with empty value
        requested_lenses = [l.strip() for l in args.lenses.split(",") if l.strip()]
    
    if args.lenses is not None:  # Flag was present (even if empty)
        missing, covered = check_lens_coverage(requested_lenses, envelope)
        # Record to ledger regardless of outcome
        try:
            _record_lens_coverage(requested_lenses, covered, missing, verdict_word)
        except LensEventError as e:
            sys.stderr.write(f"error: {e}\n")
            sys.exit(EXIT["error"])
        # If any lens missing, result must be ambiguous (exit 2)
        if missing:
            verdict_word = "ambiguous"
            exit_code = EXIT["ambiguous"]
    
    if args.ground_diff and envelope and exit_code in (0, 1):
        try:
            if os.path.islink(args.ground_diff) or not os.path.isfile(args.ground_diff):
                raise OSError(f"invalid --ground-diff: {args.ground_diff}")
            diff_txt = pathlib.Path(args.ground_diff).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            sys.stderr.write(f"error: {e}\n")
            sys.exit(EXIT["error"])
        qg = QuoteGrounder(diff_txt, repo=args.ground_repo, head_tree=args.ground_tree)
        refs_raw = envelope.get("refutations", [])
        if not isinstance(refs_raw, list):
            verdict_word = "ambiguous"
            exit_code = EXIT["ambiguous"]
        else:
            for ref_item in refs_raw:
                adj = adjudicate_refutation({}, ref_item, grounder=qg)
                if adj["keep_blocking"] and verdict_word == "pass":
                    verdict_word = "ambiguous"
                    exit_code = EXIT["ambiguous"]
                    break

    if args.owner_decisions:
        od_out = envelope.get("owner_decisions", []) if (envelope and exit_code in (0, 1)) else []
        print(json.dumps(od_out))
    else:
        print(verdict_word)
    sys.exit(exit_code)


if __name__ == "__main__":
    main(sys.argv[1:])