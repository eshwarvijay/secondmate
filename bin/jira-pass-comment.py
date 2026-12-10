#!/usr/bin/env python3
"""Render and post the Jira "automated review passed" comment (stdlib only, idempotent per PR).

  jira-pass-comment.py render --history history.json --jira-key K --pr N --head-sha SHA \
    [--tests-log tests.log] [--out body.txt] [--out-adf body.json]     # exit 3 + no output unless the final state is a pass
  jira-pass-comment.py post --body-adf body.json --jira-key K --pr N --head-sha SHA
      env: JIRA_BASE_URL JIRA_COMMENT_EMAIL JIRA_COMMENT_API_TOKEN (never printed, never in argv/URL)
  jira-pass-comment.py selfcheck

Only finding titles / file names / counts are published. Never transitions an issue.
"""
import argparse, base64, json, os, pathlib, re, sys, urllib.error, urllib.request

KEY = re.compile(r"^[A-Z][A-Z0-9]+-[0-9]+$")
SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
PROP = "secondmate-pass"
LIST_CAP = 20


def title(text):
    text = re.sub(r"```.*?```", " ", str(text), flags=re.S).replace("`", "")
    text = " ".join(text.split())
    return text if len(text) <= 120 else text[:119] + "…"

def is_pass(state):
    """Defensive re-check of the gate: a recorded non-pass final_verdict, or any open finding without a recorded waiver, is never a pass."""
    if state.get("final_verdict", "pass") != "pass": return False
    if state.get("verdict") == "pass": return True
    waived = state.get("waived_findings") if "waived_findings" in state else state.get("waivers")
    covered = {w.get("finding_id", w.get("id")) for w in state.get("waivers", []) if isinstance(w, dict)}
    return (state.get("verdict") == "fail" and bool(waived) and
            all(isinstance(f, dict) and f.get("id") in covered for f in state.get("open_findings", [])))

def summarize(history):
    first, texts = {}, {}
    for r, st in enumerate(history, 1):
        for f in list(st.get("open_findings", [])) + list(st.get("waived_findings", [])):
            if isinstance(f, dict) and f.get("id"): first.setdefault(f["id"], r); texts.setdefault(f["id"], f.get("text", ""))
    last = history[-1]
    wlogin = {w.get("finding_id"): w.get("login") for st in history for w in st.get("waivers", []) if isinstance(w, dict)}
    waived_final = {f.get("id") for f in last.get("waived_findings", []) if isinstance(f, dict)}
    fixed, waived = [], []
    for fid, r in first.items():
        t = title(texts[fid])
        if fid in waived_final: waived.append((t, f"waived by {title(wlogin.get(fid) or 'a maintainer')}")); continue
        if any(fid in st.get("superseded_finding_ids", []) for st in history[r - 1:]): fixed.append((t, "false alarm (superseded)")); continue
        gone = next((j for j in range(r + 1, len(history) + 1) if fid in history[j - 1].get("resolved_finding_ids", []) or
                     fid not in {f.get("id") for f in history[j - 1].get("open_findings", []) + history[j - 1].get("waived_findings", [])}), len(history))
        fixed.append((t, f"fixed in round {gone}"))
    lenses = sorted(k for k, v in (last.get("lens_coverage") or {}).items() if v is True)
    return dict(rounds=len(history), fixed=fixed, waived=waived, lenses=lenses, sha=str(last.get("head_sha", "")))

def test_count(log):
    try: text = pathlib.Path(log).read_text(errors="replace") if log else ""
    except OSError: return None
    for pat in (r"Tests:.*?(\d+) passed", r"(\d+) passed", r"Ran (\d+) tests?"):
        m = re.findall(pat, text)
        if m: return int(m[-1])
    return None

def listing(rows):
    lines = [f"{t} — {s}" for t, s in rows[:LIST_CAP]]
    if len(rows) > LIST_CAP: lines.append(f"and {len(rows) - LIST_CAP} more")
    return lines or ["none"]

def compose(history, key, pr, head_sha, tests_log=None):
    """Return (plain text, ADF doc) or None if the final state is not a pass."""
    if not history or not is_pass(history[-1]): return None
    s = summarize(history); n = test_count(tests_log)
    head = f"🎉 Automated review passed: {key}"
    intro = f" — Nice work. The final check on commit {head_sha[:7]} is green after {s['rounds']} round{'s' if s['rounds'] != 1 else ''}."
    fixed, waived = listing(s["fixed"]), listing(s["waived"])
    checked = (f"full test suite ({n} passed)" if n is not None else "full test suite (all tests passed)") + \
              f" and {len(s['lenses'])} review lenses ({', '.join(s['lenses']) or 'none'})."
    tail = "This is the automated review only; the merge is up to the maintainers. 👏"
    text = "\n".join([head + intro, "", "Found and fixed:"] + [f"- {l}" for l in fixed] + ["", "Waived by a maintainer:"] +
                     ([f"- {l}" for l in waived] if s["waived"] else ["none"]) + ["", "Checked: " + checked, "", tail])
    strong = lambda t: {"type": "text", "text": t, "marks": [{"type": "strong"}]}
    plain = lambda t: {"type": "text", "text": t}
    para = lambda *c: {"type": "paragraph", "content": list(c)}
    bullets = lambda ls: {"type": "bulletList", "content": [{"type": "listItem", "content": [para(plain(l))]} for l in ls]}
    adf = {"version": 1, "type": "doc", "content": [
        para(strong(head), plain(intro)), para(strong("Found and fixed:")), bullets(fixed),
        para(strong("Waived by a maintainer:")), bullets(waived) if s["waived"] else para(plain("none")),
        para(strong("Checked: "), plain(checked)), para(plain(tail)),
        para({"type": "text", "text": f"secondmate-pass-marker pr={pr}", "marks": [{"type": "code"}]})]}
    return text + "\n", adf

def urllib_http(method, url, headers, data):
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r: raw = r.read(); status = r.status
    except urllib.error.HTTPError as e: raise RuntimeError(f"Jira HTTP {e.code}") from None
    except (urllib.error.URLError, OSError): raise RuntimeError("Jira request failed (network)") from None
    return status, (json.loads(raw) if raw else None)

def post(adf, key, pr, head_sha, env=None, http=urllib_http):
    env = os.environ if env is None else env
    base, email, token = (env.get(k, "") for k in ("JIRA_BASE_URL", "JIRA_COMMENT_EMAIL", "JIRA_COMMENT_API_TOKEN"))
    if not (email and token and base):
        print("::notice::Jira pass comment skipped (missing comment credentials)"); return None
    if not KEY.match(key): raise ValueError("invalid Jira key")
    if not SHA.match(head_sha): raise ValueError("invalid head sha")
    base = base.rstrip("/")
    if not base.startswith("https://"): raise ValueError("JIRA_BASE_URL must be https")
    hdr = {"Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode(),
           "Accept": "application/json", "Content-Type": "application/json"}
    url = f"{base}/rest/api/3/issue/{key}/comment"
    marker = re.compile(rf"secondmate-pass-marker pr={pr}(?!\d)"); found = None; start = 0
    while found is None:
        _, page = http("GET", f"{url}?expand=properties&maxResults=100&startAt={start}", hdr, None)
        page = page or {}; items = page.get("comments", [])
        for c in items:
            props = [p for p in c.get("properties", []) if isinstance(p, dict) and p.get("key") == PROP]
            if any(isinstance(p.get("value"), dict) and p["value"].get("pr") == pr for p in props) or marker.search(json.dumps(c.get("body"))):
                found = c["id"]; break
        start += len(items)
        if not items or start >= page.get("total", 0): break
    payload = json.dumps({"body": adf, "properties": [{"key": PROP, "value": {"pr": pr, "head_sha": head_sha}}]}).encode()
    if found: http("PUT", f"{url}/{found}", hdr, payload); print(f"jira pass comment updated id={found}"); return found
    _, made = http("POST", url, hdr, payload); cid = (made or {}).get("id"); print(f"jira pass comment created id={cid}"); return cid

def cmd_render(a):
    if not KEY.match(a.jira_key): raise ValueError("invalid Jira key")
    res = compose(json.loads(pathlib.Path(a.history).read_text(encoding="utf-8")), a.jira_key, a.pr, a.head_sha, a.tests_log)
    if res is None: print("not a pass: no Jira comment", file=sys.stderr); return 3
    if a.out: pathlib.Path(a.out).write_text(res[0], encoding="utf-8")
    if a.out_adf: pathlib.Path(a.out_adf).write_text(json.dumps(res[1]), encoding="utf-8")
    return 0

def selfcheck():
    import tempfile
    f = lambda i, t: {"id": i, "text": t}
    hist = [{"verdict": "fail", "head_sha": "a" * 40, "open_findings": [f("F-1", "a.py:1 bug `x`"), f("F-2", "b.py:2 meh")]},
            {"verdict": "fail", "head_sha": "b" * 40, "open_findings": [f("F-2", "b.py:2 meh")], "resolved_finding_ids": ["F-1"]},
            {"verdict": "fail", "head_sha": "c" * 40, "open_findings": [], "waived_findings": [f("F-2", "b.py:2 meh")],
             "waivers": [{"finding_id": "F-2", "login": "alice"}], "lens_coverage": {"qa/coverage": True, "x": False}}]
    text, adf = compose(hist, "PROJ-1", 7, "c" * 40)
    assert "fixed in round 2" in text and "waived by alice" in text and "qa/coverage" in text and "`" not in text and adf["version"] == 1
    assert compose([{"verdict": "fail", "open_findings": [f("F-1", "x")]}], "PROJ-1", 7, "c" * 40) is None
    calls, store = [], []
    def fake(method, url, headers, data):
        calls.append(method)
        if method == "GET": return 200, {"comments": store, "total": len(store)}
        body = json.loads(data)
        if method == "POST": store.append({"id": "9", "properties": body["properties"], "body": body["body"]}); return 201, {"id": "9"}
        return 200, None
    env = {"JIRA_BASE_URL": "https://x.atlassian.net", "JIRA_COMMENT_EMAIL": "e", "JIRA_COMMENT_API_TOKEN": "t"}
    post(adf, "PROJ-1", 7, "c" * 40, env, fake); post(adf, "PROJ-1", 7, "d" * 40, env, fake)
    assert calls == ["GET", "POST", "GET", "PUT"], calls
    print("jira-pass-comment selfcheck OK")

def main(argv):
    p = argparse.ArgumentParser(); sub = p.add_subparsers(dest="cmd", required=True); sub.add_parser("selfcheck")
    r = sub.add_parser("render"); r.add_argument("--history", required=True); r.add_argument("--jira-key", required=True)
    r.add_argument("--pr", type=int, required=True); r.add_argument("--head-sha", required=True)
    r.add_argument("--tests-log"); r.add_argument("--out"); r.add_argument("--out-adf")
    q = sub.add_parser("post"); q.add_argument("--body-adf", required=True); q.add_argument("--jira-key", required=True)
    q.add_argument("--pr", type=int, required=True); q.add_argument("--head-sha", required=True)
    a = p.parse_args(argv)
    try:
        if a.cmd == "selfcheck": selfcheck()
        elif a.cmd == "render": return cmd_render(a)
        else: post(json.loads(pathlib.Path(a.body_adf).read_text(encoding="utf-8")), a.jira_key, a.pr, a.head_sha)
    except (OSError, ValueError, RuntimeError, AssertionError, TypeError, KeyError, AttributeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr); return 2
    return 0
if __name__ == "__main__": sys.exit(main(sys.argv[1:]))
