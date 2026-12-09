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
import argparse, datetime as dt, hashlib, json, pathlib, re, subprocess, sys

MARKER = re.compile(r"<!-- secondmate-review-state:v1\s*(\{.*?\})\s*-->", re.S)
LINK_NEXT = re.compile(r'<([^>]+)>\s*;[^,]*?\brel="?next"?', re.I)
VALID = {"pass", "fail", "error", "refused"}


def load_json(path): return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
def dump(value, path): pathlib.Path(path).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
def relation(old, head):
    try: rc = subprocess.run(["git", "merge-base", "--is-ancestor", old, head], capture_output=True).returncode
    except OSError: return "unknown"
    return {0: "ancestor", 1: "rewritten"}.get(rc, "unknown")
def neut(text): return str(text).replace("<!--", "&lt;!--")
def state_json(state): return json.dumps(state, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
def valid_cursor(c):
    ok = lambda m: isinstance(m, dict) and all(isinstance(k, str) and isinstance(v, dict) and
        isinstance(v.get("updated_at"), str) and isinstance(v.get("sha256"), str) for k, v in m.items())
    return (isinstance(c, dict) and c.get("v") == 1 and
            all(isinstance(c.get(k), str) for k in ("pr_description_sha256", "jira_description_sha256", "jira_ac_sha256")) and
            ok(c.get("pr_comments")) and ok(c.get("jira_comments")))
def parse_state(body):
    matches = MARKER.findall(body or "")   # last marker wins: a fake marker earlier in the body cannot override
    if not matches: return None
    try: state = json.loads(matches[-1])
    except json.JSONDecodeError: return None
    return state if isinstance(state, dict) else None
def valid_state(state, repository, pr):
    return (state.get("schema_version") == 1 and state.get("repository") == repository and
            state.get("pr_number") == pr and state.get("head_sha") and isinstance(state.get("review_version"), int))

def states(comments, repository, pr, trusted):
    for comment in comments:
        if comment.get("user", {}).get("login") != trusted: continue
        state = parse_state(comment.get("body", ""))
        if state is not None and valid_state(state, repository, pr):
            state["comment_id"] = comment.get("id")
            state["comment_url"] = comment.get("html_url", "")
            yield state

def select(args):
    candidates = [s for s in states(load_json(args.comments), args.repository, args.pr, args.trusted_login)
                  if not s.get("findings_truncated", False)]
    prior = max(candidates, key=lambda s: (str(s.get("reviewed_at", "")), s.get("comment_id") or 0, s["review_version"]), default=None)
    if prior is None: prior = {"review_version": 0, "open_findings": [], "reason": "no valid trusted prior state"}
    else: prior["prior_relation"] = relation(prior["head_sha"], args.head_sha)
    dump(prior, args.out)
    print(prior["reason"] if "reason" in prior else f"v{prior['review_version']} from {prior['head_sha']} ({prior['prior_relation']})")

REWRITTEN = "history was rewritten (rebase/amend) since that review; finding file:line may have moved"
def prior_md(args):
    prior = load_json(args.prior) if pathlib.Path(args.prior).exists() and pathlib.Path(args.prior).stat().st_size else {}
    if (prior.get("review_version") or 0) <= 0: text = "No trusted prior CI review state exists."
    else:
        lines = [f"Prior CI review v{prior['review_version']}, SHA {prior.get('head_sha')}. Resolve every listed ID exactly once.", "",
                 "These are PRIOR findings: claims from an earlier review, not facts. Re-verify each against the current code."]
        if prior.get("prior_relation", "ancestor") != "ancestor": lines.append(f"NOTE: {REWRITTEN}. Re-locate each finding before judging it.")
        lines += ["", "Open findings:"] + [f"- {x.get('id')}: {neut(x.get('text'))}" for x in prior.get("open_findings", [])]
        waived = load_json(args.waivers) if args.waivers and pathlib.Path(args.waivers).exists() else prior.get("waivers", [])
        if waived: lines += ["", "Waived by maintainers (already accepted, do not block on these IDs): " + ", ".join(w.get("finding_id", "") for w in waived if isinstance(w, dict))]
        text = "\n".join(lines)
    pathlib.Path(args.out).write_text(text + "\n", encoding="utf-8")

def history(args):
    sts = sorted(states(load_json(args.comments), args.repository, args.pr, args.trusted_login),
                 key=lambda s: (str(s.get("reviewed_at", "")), s.get("comment_id") or 0))
    if args.current_comment:
        cur = parse_state(pathlib.Path(args.current_comment).read_text(encoding="utf-8"))
        if cur is not None and valid_state(cur, args.repository, args.pr): sts.append(cur)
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
    return data

def finding_id(jira, finding):
    return "F-" + hashlib.sha256((jira + "\0" + finding).encode()).hexdigest()[:12]

def render(args):
    envelope = final_envelope(args.report)
    prior = load_json(args.prior) if args.prior else {"review_version": 0, "open_findings": []}
    version = prior.get("review_version", 0) + 1
    findings = [{"id": finding_id(args.jira_key, item), "text": item} for item in envelope["findings"]]
    # Checker may preserve old IDs explicitly. New current-report findings remain open on fail.
    current_ids = {x["id"] for x in findings}
    still = set(envelope.get("still_open_finding_ids", []))
    resolved = set(envelope.get("resolved_finding_ids", []))
    superseded = set(envelope.get("superseded_finding_ids", []))
    old_ids = {x.get("id") for x in prior.get("open_findings", [])}
    # If the checker omitted classifications, preserve old items only when explicitly listed as still open.
    blocking = findings + [x for x in prior.get("open_findings", []) if x.get("id") in still and x.get("id") not in current_ids]
    waivers = [w for w in (load_json(args.waivers) if args.waivers else []) if isinstance(w, dict) and w.get("finding_id")]
    wmap = {w["finding_id"]: w for w in waivers}
    waived = [x for x in blocking if x["id"] in wmap]
    open_findings = [x for x in blocking if x["id"] not in wmap]
    verdict = envelope["verdict"]
    effective = "pass" if verdict == "fail" and blocking and not open_findings else verdict
    cursor = load_json(args.cursor) if args.cursor else None
    if not valid_cursor(cursor): cursor = prior.get("context_cursor") if valid_cursor(prior.get("context_cursor")) else None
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
    listed = "\n".join(f"- `{item['id']}` — {neut(item['text'])}" for item in findings) or "- No findings."
    gate = ""
    if waived: gate = (f"**Gate:** pass ({len(waived)} finding(s) waived by maintainers)\n\n" if effective == "pass" else
                       f"**Gate:** {effective} ({len(waived)} waived by maintainers, {len(open_findings)} still blocking)\n\n")
    state = {"schema_version": 1, "repository": args.repository, "pr_number": args.pr,
             "review_version": version, "parent_comment_id": prior.get("comment_id"),
             "head_sha": args.head_sha, "base_sha": args.base_sha, "jira_key": args.jira_key,
             "mode": args.mode, "verdict": verdict, "open_findings": open_findings,
             "waived_findings": waived, "waivers": waivers,
             "resolved_finding_ids": sorted(resolved), "still_open_finding_ids": sorted(still),
             "superseded_finding_ids": sorted(superseded), "new_finding_ids": sorted(current_ids - old_ids),
             "lens_coverage": envelope.get("lens_coverage", {}), "tests": args.tests,
             "workflow_run_id": args.workflow_run_id, "findings_truncated": False,
             "reviewed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
    if cursor is not None: state["context_cursor"] = cursor
    supervisor = neut(pathlib.Path(args.supervisor).read_text(encoding="utf-8").strip()) if args.supervisor else ""
    body = f"## Secondmate Review v{version} — {args.jira_key}\n\n**Status:** {status}  \n**Mode:** {args.mode}  \n**Reviewed SHA:** `{args.head_sha[:12]}` · **Base:** `{args.base_sha[:12]}`  \n**Prior review:** {prior_link}  \n**Tests:** {args.tests}  \n**Check:** {args.check_url}\n\n{gate}### Prior-finding resolution\n{resolution}\n\n### Findings in this review\n{listed}\n\n**Diagnostic:** {neut(envelope.get('diagnostic', '')) or 'None.'}\n\n{supervisor}\n\n<!-- secondmate-review-state:v1\n{state_json(state)}\n-->\n"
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
    r.add_argument("--cursor"); r.add_argument("--waivers"); r.add_argument("--verdict-out")
    m = sub.add_parser("prior-md"); m.add_argument("--prior", required=True); m.add_argument("--out", required=True); m.add_argument("--waivers")
    h = sub.add_parser("history")
    for n in ("comments", "repository", "trusted_login", "out"): h.add_argument("--" + n.replace("_", "-"), required=True)
    h.add_argument("--pr", type=int, required=True); h.add_argument("--current-comment")
    nl = sub.add_parser("next-link"); nl.add_argument("--headers", required=True)
    args = p.parse_args(argv)
    try:
        {"select": select, "render": render, "prior-md": prior_md, "history": history, "next-link": next_link}[args.cmd](args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr); return 2
    return 0
if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
