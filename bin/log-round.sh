#!/usr/bin/env bash
# log-round.sh -- append one structured metrics record per checker round to an append-only JSONL ledger,
# so the supervisor can later query round counts, verdict outcomes, and recurring finding categories
# across tasks instead of only having free-text prose in the per-task audit/flow/ and audit/decision/
# entries (see bin/audit-log.py). Never rewrites prior lines -- same "append, never rewrite" convention.
#
#   log-round.sh --task ID --round N --maker claude|pi --verdict pass|fail|error|refused \
#     [--tag TAG]... [--lesson-id ID]... [--confirmed-lens LENS]... [--rejected-lens LENS]... \
#     [--cost N] [--duration N]
#   log-round.sh --selfcheck
#
# Ledger path: $SM_METRICS_LEDGER, else ./audit/metrics.jsonl. --tag is repeatable (finding categories
# the caller supplies, e.g. scope-creep, fake-test, not-committed, real-bug -- no auto-classification).
# --lesson-id is repeatable too, mirroring --tag's own "always present as an array" precedent rather
# than --cost/--duration's "absent unless given" precedent: a round's set of injected lesson ids is
# conceptually a list (like tags), not a single scalar measurement, so every downstream reader of this
# ledger can always safely iterate "lesson_ids" without checking for its absence first. Caller supplies
# the ids as-is (e.g. from lesson-lookup.py's own injection ledger for that task) -- this script never
# looks them up or validates them itself.
# --cost/--duration are optional freeform numbers the caller already has (e.g. from a herdr pane's own
# cost/elapsed display) -- this script never scrapes or parses herdr output itself.
# The record is appended via bin/ledger-lock.py (exclusive flock on "$LEDGER.lock", one whole-line
# O_APPEND write) so parallel supervisors can never interleave or tear a line.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LEDGER="${SM_METRICS_LEDGER:-audit/metrics.jsonl}"

# Validates --cost/--duration without ever interpolating the caller-supplied string into executed Python
# source -- the value travels as an argv element (sys.argv[1]), never string-built into -c code, so it
# can't inject Python regardless of content. Also rejects nan/inf/-inf: float() accepts them but they
# serialize to literal NaN/Infinity tokens, which are not valid JSON.
_is_finite_number() {
  python3 -c '
import sys, math
try:
    v = float(sys.argv[1])
except ValueError:
    sys.exit(1)
sys.exit(0 if math.isfinite(v) else 1)
' "$1"
}

if [ "${1:-}" = "--selfcheck" ]; then
  t="$(mktemp -d)"; fails=0
  L="$t/metrics.jsonl"

  SM_METRICS_LEDGER="$L" "$0" --task demo-task --round 1 --maker claude --verdict pass \
    --tag real-bug --tag scope-creep --cost 0.42 --duration 118.5
  SM_METRICS_LEDGER="$L" "$0" --task demo-task --round 2 --maker pi --verdict fail --tag fake-test

  [ "$(wc -l <"$L" | tr -d ' ')" = "2" ] || { echo "FAIL: expected 2 lines, got $(wc -l <"$L")"; fails=1; }

  python3 - "$L" <<'EOF' || fails=1
import json, sys
lines = open(sys.argv[1]).read().splitlines()
r1 = json.loads(lines[0]); r2 = json.loads(lines[1])
assert r1["task"] == "demo-task" and r1["round"] == 1, "round 1 fields wrong"
assert r1["maker"] == "claude" and r1["verdict"] == "pass", "round 1 maker/verdict wrong"
assert r1["tags"] == ["real-bug", "scope-creep"], f"round 1 tags wrong: {r1['tags']}"
assert r1["lesson_ids"] == [], f"round 1 lesson_ids should be an empty array (always present, like tags), got: {r1['lesson_ids']}"
assert r1["cost"] == 0.42 and r1["duration"] == 118.5, "round 1 cost/duration wrong"
assert "ts" in r1 and r1["ts"], "round 1 missing timestamp"
assert r2["round"] == 2 and r2["maker"] == "pi" and r2["verdict"] == "fail", "round 2 fields wrong"
assert r2["tags"] == ["fake-test"] and r2["lesson_ids"] == [], f"round 2 tags/lesson_ids wrong: {r2}"
assert "cost" not in r2 and "duration" not in r2, "round 2 optional fields should be absent, not null"
assert r1["task"] == "demo-task", "first line mutated by second append -- not append-only"
EOF
  [ "$fails" = 0 ] || echo "FAIL: appended record content wrong"

  before="$(cat "$L")"
  rc=0; SM_METRICS_LEDGER="$L" "$0" --task x --round 1 --maker bogus --verdict pass >/dev/null 2>&1 || rc=$?
  [ "$rc" != 0 ] || { echo "FAIL: bogus --maker should be rejected"; fails=1; }
  rc=0; SM_METRICS_LEDGER="$L" "$0" --task x --round 1 --maker claude --verdict bogus >/dev/null 2>&1 || rc=$?
  [ "$rc" != 0 ] || { echo "FAIL: bogus --verdict should be rejected"; fails=1; }
  rc=0; SM_METRICS_LEDGER="$L" "$0" --task x --round notanum --maker claude --verdict pass >/dev/null 2>&1 || rc=$?
  [ "$rc" != 0 ] || { echo "FAIL: non-numeric --round should be rejected"; fails=1; }
  rc=0; SM_METRICS_LEDGER="$L" "$0" --round 1 --maker claude --verdict pass >/dev/null 2>&1 || rc=$?
  [ "$rc" != 0 ] || { echo "FAIL: missing --task should be rejected"; fails=1; }
  [ "$(cat "$L")" = "$before" ] || { echo "FAIL: a rejected call still wrote to the ledger"; fails=1; }

  d="$t/nested/dir"
  SM_METRICS_LEDGER="$d/metrics.jsonl" "$0" --task y --round 1 --maker pi --verdict error >/dev/null
  [ -f "$d/metrics.jsonl" ] || { echo "FAIL: did not create missing parent directory"; fails=1; }

  # finding #1: a --cost value crafted to look like Python source must be rejected, not executed --
  # canary file proves it was never run as code, not just that the command errored.
  canary="$t/INJECTED"
  rc=0; SM_METRICS_LEDGER="$L" "$0" --task x --round 1 --maker claude --verdict pass \
    --cost "0');import pathlib;pathlib.Path('$canary').touch();print('0" >/dev/null 2>&1 || rc=$?
  [ "$rc" != 0 ] || { echo "FAIL: crafted --cost should be rejected"; fails=1; }
  [ ! -f "$canary" ] || { echo "FAIL: crafted --cost executed as Python (injection)"; fails=1; }

  # finding #2: nan/inf are valid floats but not valid JSON tokens -- must be rejected like any bad input.
  for bad in nan inf -inf Infinity; do
    rc=0; SM_METRICS_LEDGER="$L" "$0" --task x --round 1 --maker claude --verdict pass --cost "$bad" >/dev/null 2>&1 || rc=$?
    [ "$rc" != 0 ] || { echo "FAIL: --cost $bad should be rejected (non-finite)"; fails=1; }
    rc=0; SM_METRICS_LEDGER="$L" "$0" --task x --round 1 --maker claude --verdict pass --duration "$bad" >/dev/null 2>&1 || rc=$?
    [ "$rc" != 0 ] || { echo "FAIL: --duration $bad should be rejected (non-finite)"; fails=1; }
  done

  # --lesson-id: repeatable like --tag, and the two lists must never bleed into each other regardless
  # of how many of each are given -- the exact off-by-one risk the "${#tags[@]}" count-prefix scheme
  # exists to close (2 tags + 3 lesson-ids, deliberately unequal counts, deliberately both non-empty).
  L3="$t/lessons.jsonl"
  SM_METRICS_LEDGER="$L3" "$0" --task lt --round 1 --maker pi --verdict pass \
    --tag tag-a --tag tag-b --lesson-id workflow/commit-before-done --lesson-id testing/mutation-test-your-tests --lesson-id debugging/avoid-ad-hoc-debug-loops >/dev/null
  python3 - "$L3" <<'EOF' || fails=1
import json, sys
rec = json.loads(open(sys.argv[1]).read().strip())
assert rec["tags"] == ["tag-a", "tag-b"], f"tags wrong (bled with lesson_ids?): {rec['tags']}"
assert rec["lesson_ids"] == [
    "workflow/commit-before-done", "testing/mutation-test-your-tests", "debugging/avoid-ad-hoc-debug-loops",
], f"lesson_ids wrong (bled with tags?): {rec['lesson_ids']}"
EOF
  [ "$fails" = 0 ] || echo "FAIL: --tag/--lesson-id separation broken"

  # zero --tag but nonzero --lesson-id must still separate correctly (count prefix is 0, not absent).
  L4="$t/lessons-only.jsonl"
  SM_METRICS_LEDGER="$L4" "$0" --task lt2 --round 1 --maker claude --verdict pass --lesson-id solo/lesson >/dev/null
  python3 - "$L4" <<'EOF' || fails=1
import json, sys
rec = json.loads(open(sys.argv[1]).read().strip())
assert rec["tags"] == [] and rec["lesson_ids"] == ["solo/lesson"], f"zero-tag/one-lesson-id case wrong: {rec}"
EOF
  [ "$fails" = 0 ] || echo "FAIL: zero-tag/nonzero-lesson-id case broken"

  # finding #3: a tag with spaces/quotes/shell-metacharacters must survive intact through argv -> JSON.
  weird='tag with spaces "and quotes" & special;chars'
  L2="$t/weird.jsonl"
  SM_METRICS_LEDGER="$L2" "$0" --task w --round 1 --maker pi --verdict pass --tag "$weird" --lesson-id "$weird" >/dev/null
  python3 - "$L2" "$weird" <<'EOF' || fails=1
import json, sys
line, expected = open(sys.argv[1]).read().strip(), sys.argv[2]
rec = json.loads(line)
assert rec["lesson_ids"] == [expected], f"weird lesson-id mangled: {rec['lesson_ids']!r} != {[expected]!r}"
assert rec["tags"] == [expected], f"weird tag mangled: {rec['tags']!r} != {[expected]!r}"
EOF
  [ "$fails" = 0 ] || echo "FAIL: weird-tag content not preserved exactly"

  # concurrency: 12 parallel invocations -> 12 valid, distinct lines (locked whole-line appends).
  LC="$t/concurrent.jsonl"
  for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
    SM_METRICS_LEDGER="$LC" "$0" --task "par-$i" --round "$i" --maker pi --verdict pass --tag "t$i" >/dev/null &
  done
  wait
  python3 - "$LC" <<'EOF' || { echo "FAIL: concurrent log-round.sh appends lost/torn lines"; fails=1; }
import json, sys
lines = open(sys.argv[1]).read().split("\n")
assert lines.pop() == "", "ledger must end with a newline"
recs = [json.loads(x) for x in lines]
assert sorted(r["task"] for r in recs) == sorted(f"par-{i}" for i in range(1, 13)), [r["task"] for r in recs]
EOF

  # team mode: one new event file per call (no aggregate write), invalid mode value refused
  TD="$t/team/events"
  for i in 1 2 3; do SM_TEAM_MODE=1 SM_TEAM_EVENTS_DIR="$TD" SM_METRICS_LEDGER="$t/team-agg.jsonl" "$0" --task "tm-$i" --round 1 --maker pi --verdict pass 2>/dev/null; done
  [ "$(ls "$TD/metrics" | wc -l | tr -d ' ')" = 3 ] || { echo "FAIL: team mode should create 3 event files"; fails=1; }
  [ ! -e "$t/team-agg.jsonl" ] || { echo "FAIL: team mode wrote the aggregate ledger"; fails=1; }
  rc=0; SM_TEAM_MODE=true SM_METRICS_LEDGER="$t/bad-agg.jsonl" "$0" --task x --round 1 --maker pi --verdict pass >/dev/null 2>&1 || rc=$?
  [ "$rc" = 2 ] && [ ! -e "$t/bad-agg.jsonl" ] || { echo "FAIL: invalid SM_TEAM_MODE must be refused, not legacy-routed"; fails=1; }

  # --confirmed-lens / --rejected-lens: optional additive lists omitted unless non-empty
  L5="$t/lens-outcomes.jsonl"
  SM_METRICS_LEDGER="$L5" "$0" --task lo --round 1 --maker pi --verdict fail \
    --confirmed-lens qa/test-reality --rejected-lens qa/coverage >/dev/null
  python3 - "$L5" <<'EOF' || fails=1
import json, sys
rec = json.loads(open(sys.argv[1]).read().strip())
assert rec["confirmed_lenses"] == ["qa/test-reality"], rec
assert rec["rejected_lenses"] == ["qa/coverage"], rec
EOF

  rm -rf "$t"; [ "$fails" = 0 ] && echo ok; exit "$fails"
fi

task="" round="" maker="" verdict="" cost="" duration=""
tags=()
lesson_ids=()
confirmed_lenses=()
rejected_lenses=()
while [ $# -gt 0 ]; do case "$1" in
  --task) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; task="$2"; shift 2;;
  --round) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; round="$2"; shift 2;;
  --maker) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; maker="$2"; shift 2;;
  --verdict) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; verdict="$2"; shift 2;;
  --tag) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; tags+=("$2"); shift 2;;
  --lesson-id) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; lesson_ids+=("$2"); shift 2;;
  --confirmed-lens) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; confirmed_lenses+=("$2"); shift 2;;
  --rejected-lens) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; rejected_lenses+=("$2"); shift 2;;
  --cost) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; cost="$2"; shift 2;;
  --duration) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; duration="$2"; shift 2;;
  *) echo "unknown arg: $1" >&2; exit 2;;
esac; done

[ -n "$task" ] || { echo "missing --task" >&2; exit 2; }
[ -n "$round" ] || { echo "missing --round" >&2; exit 2; }
[ -n "$maker" ] || { echo "missing --maker" >&2; exit 2; }
[ -n "$verdict" ] || { echo "missing --verdict" >&2; exit 2; }
case "$round" in ''|*[!0-9]*) echo "invalid --round: $round (want a non-negative integer)" >&2; exit 2;; esac
case "$maker" in claude|pi) ;; *) echo "invalid --maker: $maker (want claude|pi)" >&2; exit 2;; esac
case "$verdict" in pass|fail|error|refused) ;; *) echo "invalid --verdict: $verdict (want pass|fail|error|refused)" >&2; exit 2;; esac
if [ -n "$cost" ]; then _is_finite_number "$cost" || { echo "invalid --cost: $cost (want a finite number)" >&2; exit 2; }; fi
if [ -n "$duration" ]; then _is_finite_number "$duration" || { echo "invalid --duration: $duration (want a finite number)" >&2; exit 2; }; fi

# SM_TEAM_MODE=1: write ONE new immutable event audit/events/metrics/<unique-id>.json via
# team-events.py (path on stderr) instead of appending to the aggregate $LEDGER. Unset/""/0 = legacy;
# any other value is a hard error (never silently legacy). A failed team write fails this command.
team_mode="$("$SCRIPT_DIR/team-events.py" mode)" || { echo "log-round: invalid SM_TEAM_MODE=${SM_TEAM_MODE:-}" >&2; exit 2; }
if [ "$team_mode" = 1 ]; then sink=("$SCRIPT_DIR/team-events.py" write --kind metrics)
else mkdir -p "$(dirname "$LEDGER")"; sink=("$SCRIPT_DIR/ledger-lock.py" append --path "$LEDGER"); fi
# tags and lesson_ids are both variable-length lists appended after a single fixed-position count
# prefix ("${#tags[@]}") so the Python side can split the one flat trailing argv list back into two
# lists without an ambiguous delimiter -- simpler and safer than a sentinel string, which could
# collide with a real tag/lesson-id value.
python3 - "$task" "$round" "$maker" "$verdict" "$cost" "$duration" \
  "${#tags[@]}" "${#lesson_ids[@]}" "${#confirmed_lenses[@]}" \
  "${tags[@]+"${tags[@]}"}" "${lesson_ids[@]+"${lesson_ids[@]}"}" \
  "${confirmed_lenses[@]+"${confirmed_lenses[@]}"}" "${rejected_lenses[@]+"${rejected_lenses[@]}"}" <<'EOF' | "${sink[@]}"
import json, sys, time
sys.dont_write_bytecode = True
task, round_, maker, verdict, cost, duration, n_tags, n_lessons, n_conf, *rest = sys.argv[1:]
n_tags, n_lessons, n_conf = int(n_tags), int(n_lessons), int(n_conf)
tags = rest[:n_tags]
lesson_ids = rest[n_tags:n_tags + n_lessons]
confirmed = [c for c in rest[n_tags + n_lessons:n_tags + n_lessons + n_conf] if c.strip()]
rejected = [r for r in rest[n_tags + n_lessons + n_conf:] if r.strip()]
rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task, "round": int(round_),
       "maker": maker, "verdict": verdict, "tags": [t for t in tags if t],
       "lesson_ids": [l for l in lesson_ids if l]}
if confirmed:
    rec["confirmed_lenses"] = confirmed
if rejected:
    rec["rejected_lenses"] = rejected
if cost:
    rec["cost"] = float(cost)
if duration:
    rec["duration"] = float(duration)
print(json.dumps(rec))
EOF
