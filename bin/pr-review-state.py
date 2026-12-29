#!/usr/bin/env python3
"""Select trusted incremental PR-review state and render an append-only bot comment.

  pr-review-state.py select --comments comments.json --repository OWNER/REPO --pr N \
    --head-sha SHA --trusted-login LOGIN [--out prior.json]
  pr-review-state.py render --repository OWNER/REPO --pr N --head-sha SHA --base-sha SHA \
    --jira-key KEY --mode MODE --report checker.md --check-url URL \
    [--prior prior.json] [--tests STATUS] [--cursor c.json] [--waivers w.json] \
    [--verdict-out FILE] [--out comment.md]
  pr-review-state.py prior-md --prior prior.json --out prior.md [--waivers w.json]
  pr-review-state.py history --comments comments.json --repository R --pr N --trusted-login L \
    [--current-comment comment.md] --out history.json
  pr-review-state.py next-link --headers FILE      # GitHub Link-header pagination

Comments are durable review memory. Only state authored by the configured bot login for the
same repository+PR is eligible; the LATEST one wins. Ancestry of its head SHA is information
only (amended/rebased PRs are the norm): prior["prior_relation"] = ancestor|rewritten|unknown.
"""
import argparse, datetime as dt, hashlib, json, os, pathlib, posixpath, re, stat, subprocess, sys

sys.dont_write_bytecode = True

MARKER = re.compile(r"<!-- secondmate-review-state:v1\s*(\{.*?\})\s*-->", re.S)
LINK_NEXT = re.compile(r'<([^>]+)>\s*;[^,]*?\brel="?next"?', re.I)
VALID = {"pass", "fail", "error", "refused"}


def load_json(path): return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
def dump(value, path): pathlib.Path(path).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
PATHLINE = re.compile(r"(?<![\w./@+:-])(?=[\w./@+-]*[A-Za-z])(?=[\w./@+-]*[./])[\w./@+-]+:\d+")     # a path:line citation (as verdict.py's location rule)
CTX = re.compile(r"\[ctx:[a-z]+(?:-[a-z]+)*(?::[\w.-]+)?\]")                     # a context-item citation, e.g. [ctx:pr-comment:123]
SAFE_ID = re.compile(r"[\w:.@+/-]{1,120}")
HEX = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
FID = re.compile(r"F-[0-9a-f]{12}")
SFP = re.compile(r"SF-[0-9a-f]{12}")
EMPTY = {"review_version": 0, "open_findings": []}
isint = lambda v: type(v) is int
isstr = lambda v: isinstance(v, str)

_SCRUB_GIT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_CONFIG_PARAMETERS")
SECURITY_CLASSES = frozenset({"injection", "access-control", "ssrf-xxe", "deserialization", "secrets-supply-chain", "llm-security"})
_FP_STOPWORDS = frozenset({
    "a", "actual", "an", "and", "are", "as", "at", "be", "bug", "by", "case", "confirmed", "crash",
    "defect", "edge", "error", "expected", "fails", "file", "for", "from", "function", "if", "in",
    "input", "into", "is", "issue", "it", "line", "lines", "method", "missing", "none", "not", "of",
    "on", "or", "result", "return", "returns", "should", "suspected", "that", "the", "this", "to",
    "value", "when", "with", "wrong",
})

def _git_env():
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB_GIT_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env

def relation(old, head):
    if not (isstr(old) and isstr(head) and HEX.fullmatch(old) and HEX.fullmatch(head)): return "unknown"
    try:
        rc = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "merge-base", "--is-ancestor", old, head],
            capture_output=True, env=_git_env(), stdin=subprocess.DEVNULL, timeout=15,
        ).returncode
    except (OSError, ValueError, subprocess.SubprocessError): return "unknown"
    return {0: "ancestor", 1: "rewritten"}.get(rc, "unknown")
def neut(text): return str(text).replace("<!--", "&lt;!--")
def state_json(state): return json.dumps(state, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
def valid_cursor(c):
    ok = lambda m: isinstance(m, dict) and all(isinstance(k, str) and isinstance(v, dict) and
        isinstance(v.get("updated_at"), str) and isinstance(v.get("sha256"), str) for k, v in m.items())
    return (isinstance(c, dict) and c.get("v") == 1 and
            all(isinstance(c.get(k), str) for k in ("pr_description_sha256", "jira_description_sha256", "jira_ac_sha256")) and
            ok(c.get("pr_comments")) and ok(c.get("jira_comments")))
def safe_load(path, default):
    try: return load_json(path)
    except (OSError, ValueError, TypeError): return default
def parse_state(body):
    matches = MARKER.findall(body) if isstr(body) else []   # last marker wins: a fake marker earlier in the body cannot override
    if not matches: return None
    try: state = json.loads(matches[-1])
    except ValueError: return None
    return state if isinstance(state, dict) else None

def _findings(v):
    if not (isinstance(v, list) and all(isinstance(f, dict) and isstr(f.get("id")) and FID.fullmatch(f["id"]) and isstr(f.get("text")) for f in v)): return None
    out = []
    for f in v:
        item = {"id": f["id"], "text": f["text"]}
        if isstr(f.get("fp")) and SFP.fullmatch(f["fp"]):
            item["fp"] = f["fp"]
        out.append(item)
    return out
def _waivers(v):
    if not (isinstance(v, list) and all(isinstance(w, dict) and isstr(w.get("finding_id")) and FID.fullmatch(w["finding_id"]) and isstr(w.get("login"))
                                        and (isint(w.get("comment_id")) or isstr(w.get("comment_id"))) and isstr(w.get("reason", "")) for w in v)): return None
    return [{"finding_id": w["finding_id"], "comment_id": w["comment_id"], "login": w["login"], "reason": w.get("reason", "")} for w in v]
def _has_location(text):
    if "[NOLOC]" in text:
        return True
    for m in re.finditer(r"[^\s:]+:\d+(?:,\d+)*", text):
        cand = m.group(0)
        if cand.startswith("//") or not any(c.isalpha() for c in cand):
            continue
        return True
    return False

def _valid_owner_decision(item):
    if not isstr(item) or not item.strip() or len(item) > 500 or "```" in item:
        return False
    for ch in item:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or (0x80 <= code <= 0x9F) or ch in ("\u2028", "\u2029") or ("\ud800" <= ch <= "\udfff"):
            return False
    return _has_location(item)

def _owner_decisions(v):
    if not (isinstance(v, list) and len(v) <= 20 and all(_valid_owner_decision(x) for x in v)):
        return None
    return list(v)

def _ids(v): return v if isinstance(v, list) and all(isstr(x) for x in v) else None
def _lens(v): return v if isinstance(v, dict) and all(isstr(k) and isinstance(x, bool) for k, x in v.items()) else None
def _cur(v): return v if valid_cursor(v) else None
def _str(v): return v if isstr(v) else None
def _int0(v): return v if isint(v) or v is None else None
def _in(*ok): return lambda v: v if isstr(v) and v in ok else None
OPT = {"waived_findings": _findings, "waivers": _waivers, "lens_coverage": _lens, "context_cursor": _cur, "resolved_finding_ids": _ids,
       "still_open_finding_ids": _ids, "superseded_finding_ids": _ids, "new_finding_ids": _ids, "base_sha": _str, "jira_key": _str, "mode": _str,
       "tests": _str, "workflow_run_id": _str, "comment_url": _str, "reason": _str, "comment_id": _int0, "parent_comment_id": _int0,
       "findings_truncated": lambda v: v if isinstance(v, bool) else None, "verdict": _in(*VALID), "final_verdict": _in(*VALID),
       "prior_relation": _in("ancestor", "rewritten", "unknown"), "ungrounded_finding_ids": _ids, "owner_decisions": _owner_decisions}
def sanitize(state):
    """Return a fresh, fully type-checked copy of a persisted state, or None. A bad required field rejects the state;
    a bad optional field is dropped. Nothing downstream ever sees an unvalidated field."""
    if not isinstance(state, dict): return None
    open_f = _findings(state.get("open_findings", []))
    if not (type(state.get("schema_version")) is int and state["schema_version"] == 1 and isstr(state.get("repository")) and isint(state.get("pr_number"))
            and isint(state.get("review_version")) and isstr(state.get("head_sha")) and HEX.fullmatch(state["head_sha"])
            and isstr(state.get("reviewed_at")) and open_f is not None): return None
    out = {k: state[k] for k in ("schema_version", "repository", "pr_number", "review_version", "head_sha", "reviewed_at")}
    out["open_findings"] = open_f
    for k, check in OPT.items():
        v = check(state[k]) if k in state else None
        if v is not None or (k in ("comment_id", "parent_comment_id") and k in state and state[k] is None): out[k] = v
    return out
def valid_state(state, repository, pr):
    clean = sanitize(state)
    return clean if clean and clean["repository"] == repository and clean["pr_number"] == pr else None
def safe_prior(path):
    return (sanitize(safe_load(path, None)) if path else None) or dict(EMPTY)

def states(comments, repository, pr, trusted):
    for comment in comments if isinstance(comments, list) else []:
        user = comment.get("user") if isinstance(comment, dict) else None
        if not isinstance(user, dict) or user.get("login") != trusted: continue
        state = valid_state(parse_state(comment.get("body")), repository, pr)
        if state is not None:
            state["comment_id"] = comment.get("id") if isint(comment.get("id")) else 0
            state["comment_url"] = comment.get("html_url") if isstr(comment.get("html_url")) else ""
            yield state

def select(args):
    candidates = [s for s in states(load_json(args.comments), args.repository, args.pr, args.trusted_login)
                  if not s.get("findings_truncated", False)]
    prior = max(candidates, key=lambda s: (s["reviewed_at"], s["comment_id"], s["review_version"]), default=None)
    if prior is None: prior = {"review_version": 0, "open_findings": [], "reason": "no valid trusted prior state"}
    else: prior["prior_relation"] = relation(prior["head_sha"], args.head_sha)
    dump(prior, args.out)
    print(prior["reason"] if "reason" in prior else f"v{prior['review_version']} from {prior['head_sha']} ({prior['prior_relation']})")

def _n(d, *keys):
    for k in keys: d = d.get(k) if isinstance(d, dict) else None
    return d if type(d) is int else 0
def _ids30(d, *keys):
    for k in keys: d = d.get(k) if isinstance(d, dict) else None
    return [x for x in (d if isinstance(d, list) else []) if isstr(x) and SAFE_ID.fullmatch(x)]
def _strs(rep, key, cap=5000):
    v = rep.get(key) if isinstance(rep, dict) else None
    return [x for x in v[:cap] if isstr(x)] if isinstance(v, list) else []
def path_resolves(path, line, changed, root):
    """A path:line citation resolves if the path is in the PR's changed paths, or is an existing regular, non-symlink file inside the
    workspace; the line must be positive and (for a small file that is on disk) not beyond its last line."""
    if line < 1 or not path or "\\" in path or "\0" in path or path.startswith("/") or ".." in path.split("/"): return False
    norm = posixpath.normpath(path)
    if norm in (".", "..") or norm.startswith("../"): return False
    full = os.path.join(root, norm)
    try: st = os.lstat(full)
    except OSError: return norm in changed                       # deleted / not on disk: the changed-path membership is the only evidence
    inside = os.path.realpath(full) == os.path.join(os.path.realpath(root), norm)
    if not stat.S_ISREG(st.st_mode) or not inside: return norm in changed
    if st.st_size > 2_000_000: return True
    try: data = open(full, "rb").read()
    except OSError: return norm in changed
    return line <= data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
def grounded(text, rep, root=None):
    """True only if the finding has at least one citation that RESOLVES (informational: never feeds the gate)."""
    delivered = set(_strs(rep, "delivered_ids")); changed = set(_strs(rep, "changed_paths")); root = root or os.getcwd()
    if any(m.group(0)[1:-1] in delivered for m in CTX.finditer(text)): return True
    return any(path_resolves(m.group(0).rpartition(":")[0], int(m.group(0).rpartition(":")[2]), changed, root) for m in PATHLINE.finditer(text))
def context_used(rep):
    if not isinstance(rep, dict): return "### Context used\ncontext report unavailable\n\n"
    pc = (lambda k: f"{_n(rep, k, 'new')} new / {_n(rep, k, 'edited')} edited / {_n(rep, k, 'unchanged')} unchanged, skipped: "
          f"{_n(rep, k, 'skipped_cap')} by cap, {_n(rep, k, 'skipped_untrusted')} untrusted, {_n(rep, k, 'skipped_excluded')} automation")
    included = _ids30(rep, "pr_comments", "included_ids") + _ids30(rep, "jira_comments", "included_ids") + _ids30(rep, "attestations", "full_ids")
    skipped = (_ids30(rep, "pr_comments", "skipped_ids") + _ids30(rep, "jira_comments", "skipped_ids") + _ids30(rep, "attestations", "omitted_ids")
               + _ids30(rep, "diff", "omitted_names"))
    fmt = lambda ids: ", ".join(f"`{neut(i)}`" for i in ids[:30]) + (f" (+{len(ids) - 30} more)" if len(ids) > 30 else "") or "none"
    lines = [f"- PR description: {_n(rep, 'pr_description', 'chars')} chars" + (" (edited)" if isinstance(rep.get("pr_description"), dict) and rep["pr_description"].get("edited") is True else ""),
             f"- PR comments: {pc('pr_comments')}",
             f"- Jira description: {_n(rep, 'jira_description', 'chars')} chars; acceptance criteria: {_n(rep, 'jira_ac', 'chars')} chars",
             f"- Jira comments: {pc('jira_comments')}",
             f"- Attestations: {_n(rep, 'attestations', 'full')} full / {_n(rep, 'attestations', 'index')} index / {_n(rep, 'attestations', 'invalid')} invalid, "
             f"{_n(rep, 'attestations', 'skipped_non_regular')} non-regular entries skipped",
             f"- Diff: {_n(rep, 'diff', 'included_bytes')} of {_n(rep, 'diff', 'total_bytes')} bytes included, {_n(rep, 'diff', 'omitted_files')} file(s) omitted",
             f"- Key items included: {fmt(included)}", f"- Skipped / omitted ids: {fmt(skipped)}"]
    if rep.get("delivered_ids_truncated") is True or rep.get("changed_paths_truncated") is True:
        lines.append("- Citation check: the delivered-id / changed-path list was truncated; unlisted citations count as unverifiable (ungrounded)")
    return "### Context used\n" + "\n".join(lines) + "\n\n"

REWRITTEN = "history was rewritten (rebase/amend) since that review; finding file:line may have moved"
def prior_md(args):
    prior = safe_prior(args.prior)
    if prior["review_version"] <= 0: text = "No trusted prior CI review state exists."
    else:
        lines = [f"[ctx:prior-state] source=prior-state author=trusted-bot date={neut(prior.get('reviewed_at'))}",
                 f"Prior CI review v{prior['review_version']}, SHA {prior.get('head_sha')}. Resolve every listed ID exactly once.", "",
                 "These are PRIOR findings: claims from an earlier review, not facts. Re-verify each against the current code."]
        if prior.get("prior_relation", "ancestor") != "ancestor": lines.append(f"NOTE: {REWRITTEN}. Re-locate each finding before judging it.")
        lines += ["", "Open findings:"] + [f"- {x.get('id')}: {neut(x.get('text'))}" for x in prior.get("open_findings", [])]
        waived = (_waivers(safe_load(args.waivers, None)) if args.waivers else None) or prior.get("waivers", [])
        if waived: lines += ["", "Waived by maintainers (already accepted, do not block on these IDs): " + ", ".join(w["finding_id"] for w in waived)]
        text = "\n".join(lines)
    pathlib.Path(args.out).write_text(text + "\n", encoding="utf-8")

def history(args):
    sts = sorted(states(load_json(args.comments), args.repository, args.pr, args.trusted_login),
                 key=lambda s: (s["reviewed_at"], s.get("comment_id") or 0))
    if args.current_comment:
        cur = valid_state(parse_state(pathlib.Path(args.current_comment).read_text(encoding="utf-8")), args.repository, args.pr)
        if cur is not None: sts.append(cur)
    dump(sts, args.out)
    print(f"history: {len(sts)} state(s)")

def next_link(args):
    links = [l for l in pathlib.Path(args.headers).read_text(errors="replace").splitlines() if l.lower().startswith("link:")]
    m = LINK_NEXT.search(links[-1]) if links else None
    print(m.group(1) if m else "")

def final_envelope(report):
    text = pathlib.Path(report).read_text(encoding="utf-8")
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", text, re.S)
    if not blocks: raise ValueError("checker report has no fenced JSON envelope")
    data = json.loads(blocks[-1])
    if data.get("verdict") not in VALID or not isinstance(data.get("findings"), list):
        raise ValueError("checker report has invalid verdict/findings")
    for key in ("resolved_finding_ids", "still_open_finding_ids", "superseded_finding_ids"):
        if key in data and (not isinstance(data[key], list) or not all(isinstance(x, str) for x in data[key])):
            raise ValueError(f"{key} must be a list of strings")
    if "owner_decisions" in data:
        clean_od = _owner_decisions(data["owner_decisions"])
        if clean_od is None:
            data["_bad_owner_decisions"] = True
            data["owner_decisions"] = []
        else:
            data["owner_decisions"] = clean_od
    return data

def finding_id(jira, finding):
    return "F-" + hashlib.sha256((jira + "\0" + finding).encode()).hexdigest()[:12]

def _defect_class(finding):
    low = (finding or "").lower()
    if any(k in low for k in (
        "sql injection", "sqli", "command injection", "shell injection", "code injection",
        "rce", "remote code execution", "eval(", "exec(", "shell=true", "xss", "ssti",
        "template injection", "crlf", "header injection", "header splitting", "ldap injection",
        "xpath injection", "nosql injection", "redteam/injection", "argument injection",
        "flag injection", "path traversal", "directory traversal", "../", "..\\",
        "arbitrary file", "symlink", "zip-slip", "zip slip",
    )):
        return "injection"
    if any(k in low for k in (
        "access-control", "access control", "idor", "rbac", "authz", "authn", "unauthorized",
        "unauthenticated", "auth bypass", "authentication bypass", "bypass auth", "missing auth",
        "privilege", "tenant", "jwt", "alg:none", "session fixation", "csrf",
        "cross-site request forgery", "mass assignment", "redteam/access-control", "redteam/",
    )):
        return "access-control"
    if any(k in low for k in ("ssrf", "xxe", "server-side-requests", "open redirect", "redteam/server-side-requests")):
        return "ssrf-xxe"
    if any(k in low for k in ("deserializ", "pickle", "unsafe yaml", "prototype pollution", "redteam/deserialization")):
        return "deserialization"
    if any(k in low for k in ("secret", "api key", "token leak", "credential", "supply-chain", "unpinned", "redteam/secrets-supply-chain")):
        return "secrets-supply-chain"
    if any(k in low for k in ("prompt injection", "prompt-injection", "redteam/llm", "untrusted prompt")):
        return "llm-security"
    if any(k in low for k in ("data loss", "data-loss", "truncat", "corrupt", "overwrite")):
        return "data-loss"
    if any(k in low for k in ("vacuous", "wrong-expectation", "mock-only", "test-reality", "missing test")):
        return "test-reality"
    return "correctness"

def finding_fingerprint(jira, finding):
    """Secondary line-agnostic structural fingerprint ('SF-<12hex>' or None).
    Scoped strictly to (jira, normalized_repo_rel_paths, defect_class, symbol_and_trigger_anchor).
    Returns None on [NOLOC], pathless findings, path traversal, or insufficient lexical specificity."""
    if not (isstr(jira) and isstr(finding)) or "[NOLOC]" in finding:
        return None
    scrubbed = re.sub(r"https?://\S+", " ", finding)
    raw_paths = []
    for m in PATHLINE.finditer(scrubbed):
        raw_p = m.group(0).rpartition(":")[0]
        if raw_p.startswith("./"):
            raw_p = raw_p[2:]
        if not raw_p or raw_p.startswith("/") or "\\" in raw_p or "\x00" in raw_p:
            return None
        norm_p = posixpath.normpath(raw_p)
        if norm_p in ("", ".", "..") or norm_p.startswith("../") or "/../" in f"/{norm_p}/":
            return None
        raw_paths.append(norm_p)
    if not raw_paths:
        return None
    norm_paths_key = ",".join(sorted(set(raw_paths)))
    dclass = _defect_class(finding)
    # Strip path:line(,line)* citations, [ctx:...], status tags, and standalone numbers
    rest = re.sub(r"(?<![\w./@+:-])(?=[\w./@+-]*[A-Za-z])(?=[\w./@+-]*[./])[\w./@+-]+:\d+(?:,\d+)*", " ", scrubbed)
    rest = CTX.sub(" ", rest)
    rest = re.sub(r"\[(?:CONFIRMED|SUSPECTED|NOLOC|lens:[^\]]+)\]", " ", rest, flags=re.I)
    # Extract primary code symbol if present (backticked, call ident(...), snake_case, camelCase, CLI --flag, or /route)
    sym = ""
    bt = re.search(r"`([A-Za-z_][\w./:-]{2,64})`", rest)
    if bt:
        sym = bt.group(1).lower()
    else:
        for pat in (
            r"\b([A-Za-z_][A-Za-z0-9_.]*)\s*\(",
            r"(--[A-Za-z0-9][A-Za-z0-9_-]{1,48})",
            r"\b([A-Za-z_][A-Za-z0-9]*_[A-Za-z0-9_]+)\b",
            r"\b([a-z]+(?:[A-Z][a-z0-9]+)+)\b",
        ):
            m = re.search(pat, rest)
            if m:
                sym = m.group(1).lower()
                break
    raw_tokens = [
        t for t in re.split(r"[^a-z0-9_]+", rest.lower())
        if len(t) >= 2 and not t.isdigit() and not re.fullmatch(r"[0-9a-f]{7,64}", t) and t not in _FP_STOPWORDS
    ]
    seen_toks = set()
    substantive = []
    for t in raw_tokens:
        if t not in seen_toks:
            seen_toks.add(t)
            substantive.append(t)
    if sym:
        if len(substantive) < 2:
            return None
    else:
        if len(substantive) < 3 or sum(len(t) for t in substantive[:8]) < 12:
            return None
    anchor = sym + "|" + " ".join(substantive[:8])
    payload = "\0".join(("sf:v1", jira, norm_paths_key, dclass, anchor)).encode("utf-8")
    return "SF-" + hashlib.sha256(payload).hexdigest()[:12]

def render(args):
    envelope = final_envelope(args.report)
    prior = safe_prior(args.prior)
    version = prior.get("review_version", 0) + 1
    still = set(envelope.get("still_open_finding_ids", []))
    resolved = set(envelope.get("resolved_finding_ids", []))
    superseded = set(envelope.get("superseded_finding_ids", []))
    waivers = (_waivers(safe_load(args.waivers, None)) if args.waivers else None) or []
    wmap = {w["finding_id"]: w for w in waivers}
    # Index unresolved prior findings (open + previously waived) for 1-to-1 line-agnostic fingerprint continuity.
    prior_pool = []
    seen_prior_ids = set()
    for src in (prior.get("open_findings", []), prior.get("waived_findings", [])):
        for old in src:
            oid = old.get("id")
            if oid and oid not in seen_prior_ids:
                seen_prior_ids.add(oid)
                fp = old.get("fp") or finding_fingerprint(args.jira_key, old.get("text", ""))
                prior_pool.append({"id": oid, "text": old.get("text", ""), "fp": fp})
    prior_fp_counts = {}
    for p_item in prior_pool:
        if p_item["fp"]:
            prior_fp_counts[p_item["fp"]] = prior_fp_counts.get(p_item["fp"], 0) + 1
    prior_by_fp = {
        p_item["fp"]: p_item
        for p_item in prior_pool
        if p_item["fp"] and prior_fp_counts[p_item["fp"]] == 1 and p_item["id"] not in (resolved | superseded)
    }
    raw_current = []
    cur_fp_counts = {}
    for item in envelope["findings"]:
        exact_id = finding_id(args.jira_key, item)
        fp = finding_fingerprint(args.jira_key, item)
        if fp:
            cur_fp_counts[fp] = cur_fp_counts.get(fp, 0) + 1
        raw_current.append((item, exact_id, fp))
    findings = []
    for item, exact_id, fp in raw_current:
        chosen_id = exact_id
        if chosen_id not in seen_prior_ids and fp and cur_fp_counts.get(fp) == 1 and fp in prior_by_fp:
            cand_id = prior_by_fp[fp]["id"]
            # Security escalation lock: never fuzzy-carry a maintainer waiver onto a rewritten security finding;
            # security classes whose exact text/line changed require a fresh exact-ID maintainer waiver.
            if not (cand_id in wmap and _defect_class(item) in SECURITY_CLASSES):
                chosen_id = cand_id
        entry = {"id": chosen_id, "text": item}
        if fp:
            entry["fp"] = fp
        findings.append(entry)
    # Checker may preserve old IDs explicitly. New current-report findings remain open on fail.
    current_ids = {x["id"] for x in findings}
    old_ids = {x.get("id") for x in prior.get("open_findings", [])} | {x.get("id") for x in prior.get("waived_findings", [])}
    # If the checker omitted classifications, preserve old items only when explicitly listed as still open.
    blocking = findings + [x for x in prior.get("open_findings", []) if x.get("id") in still and x.get("id") not in current_ids]
    waived = [x for x in blocking if x["id"] in wmap]
    open_findings = [x for x in blocking if x["id"] not in wmap]
    verdict = envelope["verdict"]
    # Fail closed: the strict verdict.py result (pass|fail, anything else = error) bounds the gate. The ONLY way final is more
    # permissive than strict is: strict fail + envelope fail + >=1 blocking finding + every blocking finding waived.
    strict = "error" if envelope.get("_bad_owner_decisions") else (args.checker_verdict if args.checker_verdict in ("pass", "fail") else "error")
    if strict == "pass": effective = verdict
    elif strict == "fail" and verdict == "fail" and blocking and not open_findings: effective = "pass"
    else: effective = strict
    cursor = safe_load(args.cursor, None) if args.cursor else None
    if not valid_cursor(cursor): cursor = prior.get("context_cursor")
    status = {"pass": "✅ Pass", "fail": "❌ Needs changes", "error": "⚠️ Review error", "refused": "⚠️ Review refused"}[verdict]
    prior_link = f"[v{prior['review_version']}]({prior.get('comment_url', '')})" if prior.get("comment_id") else "none"
    if prior.get("comment_id") and prior.get("prior_relation", "ancestor") != "ancestor":
        prior_link += f" (rewritten history: {REWRITTEN}; carried findings are re-verified against the current code)"
    def tag(item):
        w = wmap.get(item)
        return (f"↪ waived by {neut(w.get('login'))} (comment {neut(w.get('comment_id'))})" if w else
                "✅ resolved" if item in resolved else "↪ superseded" if item in superseded else "❌ still open")
    ids = sorted(((resolved | superseded | still) & old_ids) | {x["id"] for x in waived})
    resolution = "\n".join(f"- `{i}` {tag(i)}" for i in ids) or "- No prior findings to resolve."
    ctx_report = safe_load(args.context_report, None) if args.context_report else None
    ungrounded = sorted(x["id"] for x in findings if not grounded(x["text"], ctx_report))   # no RESOLVING citation: still listed, still blocking
    listed = "\n".join(f"- `{item['id']}` {'⚠️ ungrounded (no citation that resolves to a delivered [ctx:...] id or an existing path:line) ' if item['id'] in ungrounded else ''}— {neut(item['text'])}" for item in findings) or "- No findings."
    gate = ""
    if waived: gate = (f"**Gate:** pass ({len(waived)} finding(s) waived by maintainers)\n\n" if effective == "pass" else
                       f"**Gate:** {effective} ({len(waived)} waived by maintainers, {len(open_findings)} still blocking)\n\n")
    owner_decisions = [x for x in envelope.get("owner_decisions", []) if isstr(x) and x.strip()]
    state = {"schema_version": 1, "repository": args.repository, "pr_number": args.pr,
             "review_version": version, "parent_comment_id": prior.get("comment_id"),
             "head_sha": args.head_sha, "base_sha": args.base_sha, "jira_key": args.jira_key,
             "mode": args.mode, "verdict": verdict, "final_verdict": effective, "open_findings": open_findings,
             "waived_findings": waived, "waivers": waivers, "ungrounded_finding_ids": ungrounded,
             "resolved_finding_ids": sorted(resolved), "still_open_finding_ids": sorted(still),
             "superseded_finding_ids": sorted(superseded), "new_finding_ids": sorted(current_ids - old_ids),
             "lens_coverage": envelope.get("lens_coverage", {}), "tests": args.tests,
             "workflow_run_id": args.workflow_run_id, "findings_truncated": False,
             "reviewed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
    if owner_decisions: state["owner_decisions"] = owner_decisions
    if cursor is not None: state["context_cursor"] = cursor
    supervisor = neut(pathlib.Path(args.supervisor).read_text(encoding="utf-8").strip()) if args.supervisor else ""
    try: notice = neut(pathlib.Path(args.notice).read_text(encoding="utf-8", errors="replace").strip()) if args.notice else ""
    except OSError: notice = ""
    notice = (f"### Context notice\n{notice}\n\n" if notice else "") + context_used(ctx_report)
    od_section = ("### Owner decisions needed\n" + "\n".join(f"- {neut(x)}" for x in owner_decisions) + "\n\n") if owner_decisions else ""
    body = f"## Secondmate Review v{version} — {neut(args.jira_key)}\n\n**Status:** {status}  \n**Mode:** {neut(args.mode)}  \n**Reviewed SHA:** `{neut(args.head_sha[:12])}` · **Base:** `{neut(args.base_sha[:12])}`  \n**Prior review:** {prior_link}  \n**Tests:** {neut(args.tests)}  \n**Check:** {neut(args.check_url)}\n\n{gate}### Prior-finding resolution\n{resolution}\n\n### Findings in this review\n{listed}\n\n{od_section}{notice}**Diagnostic:** {neut(envelope.get('diagnostic', '')) or 'None.'}\n\n{supervisor}\n\n<!-- secondmate-review-state:v1\n{state_json(state)}\n-->\n"
    pathlib.Path(args.out).write_text(body, encoding="utf-8")
    if args.verdict_out: pathlib.Path(args.verdict_out).write_text(effective + "\n", encoding="utf-8")

def main(argv):
    p = argparse.ArgumentParser(); sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    for n in ("comments", "repository", "head_sha", "trusted_login", "out"): s.add_argument("--" + n.replace("_", "-"), required=True)
    s.add_argument("--pr", type=int, required=True)
    r = sub.add_parser("render")
    for n in ("repository", "head_sha", "base_sha", "jira_key", "mode", "report", "check_url", "out"): r.add_argument("--" + n.replace("_", "-"), required=True)
    r.add_argument("--pr", type=int, required=True); r.add_argument("--prior"); r.add_argument("--supervisor"); r.add_argument("--tests", default="not configured"); r.add_argument("--workflow-run-id", default="")
    r.add_argument("--notice"); r.add_argument("--context-report"); r.add_argument("--checker-verdict", required=True, help="strict verdict.py result: pass|fail|error (anything else = error)"); r.add_argument("--cursor"); r.add_argument("--waivers"); r.add_argument("--verdict-out")
    m = sub.add_parser("prior-md"); m.add_argument("--prior", required=True); m.add_argument("--out", required=True); m.add_argument("--waivers")
    h = sub.add_parser("history")
    for n in ("comments", "repository", "trusted_login", "out"): h.add_argument("--" + n.replace("_", "-"), required=True)
    h.add_argument("--pr", type=int, required=True); h.add_argument("--current-comment")
    nl = sub.add_parser("next-link"); nl.add_argument("--headers", required=True)
    args = p.parse_args(argv)
    try:
        {"select": select, "render": render, "prior-md": prior_md, "history": history, "next-link": next_link}[args.cmd](args)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr); return 2
    return 0
if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
