#!/usr/bin/env bash
# spawn-sub-sup.sh -- harness-neutral launcher for ONE fresh headless Claude Code sub-agent-supervisor
# running ONE secondmate task (solo or batch dispatch), reporting completion through
# dispatch-report.py's exit-code contract. It only composes prompts and parses tags -- it never
# duplicates claim-ledger.py / hold.py / merge-sequencer.sh logic, and launches exactly one
# sub-supervisor per invocation (no retry/timeout/watchdog, no multi-task fan-out -- that's the
# top-level dispatcher's job).
#
#   spawn-sub-sup.sh --task-id ID --mode solo|batch [--batch-id ID] [--repo DIR] [--log-dir DIR]
#                     [--prompt-file FILE] [--max-checker-rounds N] [--budget-usd C]
#   (--max-checker-rounds default 6, --budget-usd default 15.00; 0 means unlimited in either;
#    both render into the prompt templates' BUDGET CONTRACT section)
#   spawn-sub-sup.sh --selfcheck
#
# Exit codes (relayed straight from dispatch-report.py, except 5 which is this script's own):
#   0 SM_DONE_MERGED   1 SM_REFUSED   2 SM_STUCK_NEED_HUMAN (also: batch self-merge violation)
#   3 no tag found     4 SM_READY_UNMERGED
#   5 claude subprocess crashed/was killed -- dispatch-report.py is NEVER invoked on this path
#   6 SM_DONE_REPORT   (zero-diff verified spike / audit-only report completion)
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_ID_RE='^[A-Za-z0-9_-]{1,128}$'   # same shape claim-ledger.py's _TASK_ID_RE enforces

validate_id() {
  local label="$1" val="$2"
  if [[ ! "$val" =~ $_ID_RE ]]; then
    echo "invalid --$label '$val' (must match ${_ID_RE})" >&2
    exit 2
  fi
}

# Non-negative-number shape for the two budget-cap flags (0 is the "unlimited" sentinel, never a
# cap of zero). Negative and non-numeric values are both rejected with exit 2 -- the same posture
# validate_id takes for id-shaped flags.
_NONNEG_NUM_RE='^[0-9]+([.][0-9]+)?$'

validate_nonneg_number() {
  local label="$1" val="$2"
  if [[ ! "$val" =~ $_NONNEG_NUM_RE ]]; then
    echo "invalid --$label '$val' (must be a non-negative number, e.g. 6 or 15.00; 0 means unlimited)" >&2
    exit 2
  fi
}

# True iff an already-VALIDATED non-negative number is numerically zero ("0", "00", "0.0",
# "0.00" -- every digit a zero). Stripping all '0' digits then leaves "" (integer form) or "."
# (fractional form); any nonzero value leaves at least one nonzero digit behind, so the zero
# test needs no external process.
value_is_zero() {
  local stripped="${1//0/}"
  [ -z "$stripped" ] || [ "$stripped" = "." ]
}

# Atomically opens fd 9 for writing to a predictable artifact path (prompt/log/result), failing with
# no fd leaked if ANYTHING already exists there -- regular file or symlink (even dangling), checked by
# the kernel's own O_EXCL at open() time, never a separate stat-then-write step a concurrent attacker
# could win a race against by swapping in a symlink between the check and the write.
exclusive_open() {
  local path="$1" rc
  set -C
  exec 9> "$path"
  rc=$?
  set +C
  return "$rc"
}

# Substitutes {{TASK_ID}}/{{OWNER}}/{{REPO}}/{{MODE}}/{{BATCH_ID}}/{{MAX_CHECKER_ROUNDS}}/{{BUDGET_USD}}
# into a template file's contents. batch_id may be "" (solo mode never has one); the two budget-cap
# display strings arrive already sentinel-resolved (a validated flag value, or the literal word
# "unlimited" for the 0 sentinel -- never a bare 0 the prompt could misread as a zero cap).
# Prints the rendered prompt to stdout.
render_prompt() {
  local mode="$1" task_id="$2" owner="$3" repo="$4" batch_id="$5" max_rounds="$6" budget_usd="$7" template_file="$8"
  local prompt
  # Check the ACTUAL read's own exit status, not just an earlier -r check -- the file can pass that
  # check and still fail to read moments later (deleted, permissions changed, unmounted, etc). On
  # failure, return nonzero with no stdout, so the caller never gets a silently-empty prompt.
  prompt="$(cat "$template_file")" || return 1
  prompt="${prompt//\{\{TASK_ID\}\}/$task_id}"
  prompt="${prompt//\{\{OWNER\}\}/$owner}"
  prompt="${prompt//\{\{REPO\}\}/$repo}"
  prompt="${prompt//\{\{MODE\}\}/$mode}"
  if [ -n "$batch_id" ]; then
    prompt="${prompt//\{\{BATCH_ID\}\}/$batch_id}"
  fi
  prompt="${prompt//\{\{MAX_CHECKER_ROUNDS\}\}/$max_rounds}"
  prompt="${prompt//\{\{BUDGET_USD\}\}/$budget_usd}"
  printf '%s' "$prompt"
}

# Reads an --output-format stream-json --verbose NDJSON log, prints the LAST line's "result" field
# whose "type" is "result". Prints nothing (empty) if no such line exists. Malformed/non-JSON lines
# are skipped silently -- NDJSON streams can interleave non-result events freely. Takes a path
# argument (used by isolated selfcheck tests against a real file), or reads stdin when called with
# no argument (the real end-to-end path: fed the already-captured claude output directly, so this
# never re-opens the log artifact's path from scratch after the fact).
extract_result() {
  python3 -c '
import json, sys
last = None
f = open(sys.argv[1]) if len(sys.argv) > 1 else sys.stdin
for line in f:
    line = line.strip()
    if not line:
        continue
    try:
        obj = json.loads(line)
    except ValueError:
        continue
    if isinstance(obj, dict) and obj.get("type") == "result" and isinstance(obj.get("result"), str):
        last = obj["result"]
if last is not None:
    sys.stdout.write(last)
' "$@"
}

if [ "${1:-}" = "--selfcheck" ]; then
  # Defense in depth: an ambient exported `claude` shell function must never shadow the synthetic
  # stub below (the real fix is `command claude` at the launch site; this just closes the gap for
  # any child "$0" invocation forked from this selfcheck process too).
  unset -f claude 2>/dev/null || true
  fails=0
  t="$(mktemp -d)"

  # --- argv validation ---
  rc=0; "$0" --mode solo >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: missing --task-id ($rc)"; fails=1; }
  rc=0; "$0" --task-id t1 >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: missing --mode ($rc)"; fails=1; }
  rc=0; "$0" --task-id t1 --mode batch >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: batch without --batch-id ($rc)"; fails=1; }
  rc=0; "$0" --task-id t1 --mode solo --batch-id b1 >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: solo with extraneous --batch-id ($rc)"; fails=1; }
  rc=0; "$0" --task-id 'bad id!' --mode solo >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: invalid --task-id shape ($rc)"; fails=1; }
  rc=0; "$0" --task-id t1 --mode batch --batch-id 'bad id!' >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: invalid --batch-id shape ($rc)"; fails=1; }
  rc=0; "$0" --task-id t1 --mode wat >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: unknown --mode ($rc)"; fails=1; }
  rc=0; "$0" --task-id t1 --mode solo --max-checker-rounds -1 >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: negative --max-checker-rounds ($rc)"; fails=1; }
  rc=0; "$0" --task-id t1 --mode solo --max-checker-rounds abc >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: non-numeric --max-checker-rounds ($rc)"; fails=1; }
  rc=0; "$0" --task-id t1 --mode solo --budget-usd -0.01 >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: negative --budget-usd ($rc)"; fails=1; }
  rc=0; "$0" --task-id t1 --mode solo --budget-usd 12.3.4 >/dev/null 2>&1 || rc=$?; [ "$rc" = 2 ] || { echo "FAIL: non-numeric --budget-usd ($rc)"; fails=1; }
  # value_is_zero: the 0 = "unlimited" sentinel's zero test, unit-level -- every digit zero means
  # zero (so a "0.00" flag value renders "unlimited" too); any nonzero digit anywhere means not.
  value_is_zero 0      || { echo "FAIL: value_is_zero(0) is false"; fails=1; }
  value_is_zero 0.00   || { echo "FAIL: value_is_zero(0.00) is false"; fails=1; }
  value_is_zero 10     && { echo "FAIL: value_is_zero(10) is true"; fails=1; }
  value_is_zero 0.10   && { echo "FAIL: value_is_zero(0.10) is true"; fails=1; }

  # --- template placeholder substitution (solo + batch), incl. the BUDGET CONTRACT values ---
  out="$(render_prompt solo T1 sm-T1 /repo/x solo 6 15.00 "$SCRIPT_DIR/spawn-sub-sup-prompt-solo.txt")"
  echo "$out" | grep -q 'task-id: T1'   || { echo "FAIL: solo template task-id not substituted"; fails=1; }
  echo "$out" | grep -q 'owner:   sm-T1' || { echo "FAIL: solo template owner not substituted"; fails=1; }
  echo "$out" | grep -q 'repo:    /repo/x' || { echo "FAIL: solo template repo not substituted"; fails=1; }
  echo "$out" | grep -q 'max-checker-rounds: 6$' || { echo "FAIL: solo template default max-checker-rounds (6) not substituted"; fails=1; }
  echo "$out" | grep -Eq 'budget-usd: +15\.00$' || { echo "FAIL: solo template default budget-usd (15.00) not substituted"; fails=1; }
  echo "$out" | grep -qF 'SM_STUCK_NEED_HUMAN:budget-exceeded' || { echo "FAIL: solo template missing budget-exceeded abort instruction"; fails=1; }
  echo "$out" | grep -qF '{{' && { echo "FAIL: solo template left an unsubstituted placeholder"; fails=1; }
  out="$(render_prompt batch T2 sm-T2 /repo/y B9 6 15.00 "$SCRIPT_DIR/spawn-sub-sup-prompt-batch.txt")"
  echo "$out" | grep -q 'task-id:  T2'  || { echo "FAIL: batch template task-id not substituted"; fails=1; }
  echo "$out" | grep -q 'batch-id: B9'  || { echo "FAIL: batch template batch-id not substituted"; fails=1; }
  echo "$out" | grep -q 'max-checker-rounds: 6$' || { echo "FAIL: batch template default max-checker-rounds (6) not substituted"; fails=1; }
  echo "$out" | grep -Eq 'budget-usd: +15\.00$' || { echo "FAIL: batch template default budget-usd (15.00) not substituted"; fails=1; }
  echo "$out" | grep -qF 'SM_STUCK_NEED_HUMAN:budget-exceeded' || { echo "FAIL: batch template missing budget-exceeded abort instruction"; fails=1; }
  echo "$out" | grep -qF '{{' && { echo "FAIL: batch template left an unsubstituted placeholder"; fails=1; }
  # explicit budget-cap override values substitute verbatim; 0 arrives here already
  # sentinel-resolved as the literal word "unlimited" (never a bare 0) -- both templates.
  out="$(render_prompt solo T4 sm-T4 /repo/x solo 3 22.50 "$SCRIPT_DIR/spawn-sub-sup-prompt-solo.txt")"
  echo "$out" | grep -q 'max-checker-rounds: 3$' || { echo "FAIL: solo template override max-checker-rounds (3) not substituted"; fails=1; }
  echo "$out" | grep -Eq 'budget-usd: +22\.50$' || { echo "FAIL: solo template override budget-usd (22.50) not substituted"; fails=1; }
  out="$(render_prompt batch T5 sm-T5 /repo/y B8 unlimited unlimited "$SCRIPT_DIR/spawn-sub-sup-prompt-batch.txt")"
  echo "$out" | grep -q 'max-checker-rounds: unlimited$' || { echo "FAIL: batch template unlimited max-checker-rounds not substituted"; fails=1; }
  echo "$out" | grep -Eq 'budget-usd: +unlimited$' || { echo "FAIL: batch template unlimited budget-usd not substituted"; fails=1; }

  # render_prompt must detect a failed read of template_file itself (not just rely on an earlier
  # stat-based -r check elsewhere) and return nonzero with no stdout. A directory is a deterministic,
  # non-racing way to construct "exists and even passes -r" yet still fails an actual `cat` read.
  mkdir -p "$t/render_prompt_unreadable_dir"
  if render_prompt solo T3 sm-T3 /repo/z solo 6 15.00 "$t/render_prompt_unreadable_dir" >/dev/null 2>"$t/render_prompt_fail.err"; then
    echo "FAIL: render_prompt should return nonzero when its template_file's actual read fails, but it succeeded"
    fails=1
  fi

  # --- stream-json extraction (isolated, no claude process involved) ---
  log1="$t/r1.log"
  printf '%s\n' \
    '{"type":"system","subtype":"init"}' \
    'not even json' \
    '{"type":"result","result":"first (ignored)"}' \
    '{"type":"assistant","message":{}}' \
    '{"type":"result","result":"SM_DONE_MERGED:abc123"}' \
    > "$log1"
  [ "$(extract_result "$log1")" = "SM_DONE_MERGED:abc123" ] || { echo "FAIL: extract_result did not take the LAST result line"; fails=1; }
  log2="$t/r2.log"
  printf '%s\n' '{"type":"system"}' '{"type":"assistant","message":{}}' > "$log2"
  [ -z "$(extract_result "$log2")" ] || { echo "FAIL: extract_result should be empty when no result line exists"; fails=1; }

  # --- fake claude harness for end-to-end dispatch-report.py integration + the two cross-checks ---
  fakebin="$t/fakebin"; mkdir -p "$fakebin"
  cat > "$fakebin/claude" <<'FAKE'
#!/usr/bin/env bash
[ -n "${CLAUDE_INVOKED_MARKER:-}" ] && : > "$CLAUDE_INVOKED_MARKER"
case "${FAKE_CLAUDE_BEHAVIOR:-ok}" in
  crash)
    echo '{"type":"system"}'
    exit 7
    ;;
  no_tag)
    echo '{"type":"system"}'
    echo '{"type":"result","result":"ran clean, nothing taggable here"}'
    ;;
  batch_violation)
    echo '{"type":"system"}'
    printf '%s\n' '{"type":"result","result":"work done\nSM_DONE_MERGED:deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"}'
    ;;
  claim_token)
    echo '{"type":"system"}'
    printf '%s\n' '{"type":"result","result":"SM_CLAIM_TOKEN:tok-xyz\nSM_READY_UNMERGED:cafef00dcafef00dcafef00dcafef00dcafef00d"}'
    ;;
  slow)
    sleep 1
    echo '{"type":"system"}'
    echo '{"type":"result","result":"SM_DONE_MERGED:5a0105ca5a0105ca5a0105ca5a0105ca5a0105ca"}'
    ;;
  non_string_result)
    echo '{"type":"system"}'
    echo '{"type":"result","result":{"unexpected":"object"}}'
    ;;
  short_sha_done)
    echo '{"type":"system"}'
    echo '{"type":"result","result":"SM_DONE_MERGED:cafef00d"}'
    ;;
  short_sha_ready)
    echo '{"type":"system"}'
    echo '{"type":"result","result":"SM_READY_UNMERGED:deadbeef"}'
    ;;
  done_report)
    echo '{"type":"system"}'
    echo '{"type":"result","result":"SM_DONE_REPORT:spike-auth-01"}'
    ;;
  bad_done_report)
    echo '{"type":"system"}'
    echo '{"type":"result","result":"SM_DONE_REPORT:bad id with spaces!"}'
    ;;
  *)
    echo '{"type":"system"}'
    echo '{"type":"result","result":"SM_DONE_MERGED:cafef00dcafef00dcafef00dcafef00dcafef00d"}'
    ;;
esac
FAKE
  chmod +x "$fakebin/claude"
  repo_dir="$t/repo"; mkdir -p "$repo_dir"

  # 1) ordinary solo success: dispatch-report.py's own exit 0, result relayed, no crash/violation noise.
  log_dir="$t/run1"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok "$0" --task-id ok1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run1.err")" || rc=$?
  [ "$rc" = 0 ] || { echo "FAIL: ordinary solo success exit ($rc)"; fails=1; }
  echo "$out" | grep -q 'SM_DONE_MERGED:cafef00dcafef00dcafef00dcafef00dcafef00d' || { echo "FAIL: ordinary solo success did not relay dispatch-report.py output"; fails=1; }

  # 2) crash disambiguation: claude killed/nonzero -> exit 5, stderr banner, dispatch-report.py NEVER run
  #    (no .result file is ever written on this path).
  log_dir="$t/run2"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=crash "$0" --task-id crash1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run2.err")" || rc=$?
  [ "$rc" = 5 ] || { echo "FAIL: crashed claude subprocess exit ($rc, want 5)"; fails=1; }
  grep -qi 'crash' "$t/run2.err" || { echo "FAIL: no crash banner on stderr"; fails=1; }
  [ -f "$log_dir/sm-crash1.result" ] && { echo "FAIL: .result file written despite claude crashing"; fails=1; }

  # 3) clean-but-no-tag must NOT be confused with a crash: exit 3, dispatch-report.py's own malformed code.
  log_dir="$t/run3"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=no_tag "$0" --task-id notag1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run3.err")" || rc=$?
  [ "$rc" = 3 ] || { echo "FAIL: clean-no-tag exit ($rc, want 3)"; fails=1; }

  # 4) batch self-merge contract violation: a batch-mode run whose final tag is SM_DONE_MERGED (not
  #    SM_READY_UNMERGED) must be caught, logged distinctly, and exit dispatch-report.py's own code 2 --
  #    never 0, never a freshly invented code.
  log_dir="$t/run4"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=batch_violation "$0" --task-id bv1 --mode batch --batch-id bb1 --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run4.err")" || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: batch self-merge violation exit ($rc, want 2)"; fails=1; }
  grep -qi 'SELF-MERGE' "$t/run4.err" || { echo "FAIL: batch self-merge violation not logged with distinct wording"; fails=1; }
  grep -q 'generic' "$t/run4.err" && { echo "FAIL: batch violation wording looks like a generic stuck message"; fails=1; }

  # 5) the SAME SM_DONE_MERGED tag under solo mode is NOT a violation -- exit stays 0.
  log_dir="$t/run5"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=batch_violation "$0" --task-id sv1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run5.err")" || rc=$?
  [ "$rc" = 0 ] || { echo "FAIL: solo mode with SM_DONE_MERGED should exit 0, not treat it as a violation ($rc)"; fails=1; }

  # 6) SM_CLAIM_TOKEN relay: best-effort, printed when present, never a second source of truth (it is
  #    never consulted for the exit code -- the tag line alone drives that, as case 1 above shows).
  log_dir="$t/run6"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=claim_token "$0" --task-id ct1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run6.err")" || rc=$?
  [ "$rc" = 4 ] || { echo "FAIL: claim-token case exit ($rc, want 4 for SM_READY_UNMERGED)"; fails=1; }
  echo "$out" | grep -q 'SM_CLAIM_TOKEN:tok-xyz' || { echo "FAIL: SM_CLAIM_TOKEN not relayed"; fails=1; }

  # 7) --prompt-file overrides the mode's built-in template, same placeholders still substituted.
  custom="$t/custom.txt"; printf 'CUSTOM TEMPLATE task={{TASK_ID}} owner={{OWNER}}\n' > "$custom"
  log_dir="$t/run7"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok "$0" --task-id pf1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" --prompt-file "$custom" 2>"$t/run7.err")" || rc=$?
  [ "$rc" = 0 ] || { echo "FAIL: --prompt-file run exit ($rc)"; fails=1; }
  grep -q 'CUSTOM TEMPLATE task=pf1 owner=sm-pf1' "$log_dir/sm-pf1.prompt" || { echo "FAIL: --prompt-file override not rendered with substituted placeholders"; fails=1; }

  # 7b) an unreadable --prompt-file must stop with a clear config error BEFORE claude ever launches --
  #     never silently proceed with an empty/partial prompt and relay a false success tag.
  unreadable="$t/unreadable.txt"; printf 'should never be read or used\n' > "$unreadable"; chmod 000 "$unreadable"
  claude_marker="$t/claude_invoked_marker"; rm -f "$claude_marker"
  log_dir="$t/run7b"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok CLAUDE_INVOKED_MARKER="$claude_marker" "$0" --task-id pfunreadable --mode solo --repo "$repo_dir" --log-dir "$log_dir" --prompt-file "$unreadable" 2>"$t/run7b.err")" || rc=$?
  chmod 644 "$unreadable"
  [ "$rc" = 2 ] || { echo "FAIL: unreadable --prompt-file should exit 2 (got $rc)"; fails=1; }
  grep -qi 'not readable' "$t/run7b.err" || { echo "FAIL: unreadable --prompt-file refusal message missing"; fails=1; }
  [ -f "$claude_marker" ] && { echo "FAIL: claude was invoked despite an unreadable --prompt-file"; fails=1; }

  # 7c) TOCTOU variant of 7b, end-to-end: the file passes the EARLIER -r check (it's a real,
  #     genuinely readable file), but the ACTUAL read inside render_prompt still fails (deleted,
  #     permissions changed, unmounted mid-race, per the checker's exact repro). Rather than a real
  #     race (unreliable -- the exact lesson learned fixing 8c/8d last round), deterministically
  #     force the failure by overriding `cat` on PATH to fail unconditionally for this one
  #     invocation: the earlier -f/-r checks are bash BUILTINS that never call the external `cat`
  #     binary at all, so they still pass normally against the real file; only render_prompt's own
  #     `cat "$template_file"` call is intercepted.
  fakecat="$t/fakecatbin"; mkdir -p "$fakecat"
  cat > "$fakecat/cat" <<'FAKECAT'
#!/usr/bin/env bash
echo "cat: $1: Permission denied (simulated TOCTOU failure for selfcheck)" >&2
exit 1
FAKECAT
  chmod +x "$fakecat/cat"
  toctou_template="$t/toctou_template.txt"; printf 'real content {{TASK_ID}}\n' > "$toctou_template"
  claude_marker2="$t/claude_invoked_marker2"; rm -f "$claude_marker2"
  log_dir="$t/run7c"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakecat:$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok CLAUDE_INVOKED_MARKER="$claude_marker2" "$0" --task-id toctoutest --mode solo --repo "$repo_dir" --log-dir "$log_dir" --prompt-file "$toctou_template" 2>"$t/run7c.err")" || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: TOCTOU-failed template read should exit 2 (got $rc)"; fails=1; }
  grep -qi 'failed to read' "$t/run7c.err" || { echo "FAIL: TOCTOU-failed template read refusal message missing"; fails=1; }
  [ -f "$claude_marker2" ] && { echo "FAIL: claude was invoked despite the template read failing after the earlier readability check passed"; fails=1; }

  # 7d) budget caps end-to-end: --max-checker-rounds/--budget-usd flow from argv through validation
  #     and the 0 = unlimited sentinel into the .prompt artifact's BUDGET CONTRACT -- defaults,
  #     explicit overrides, and the 0 sentinel, on BOTH templates. (The batch run uses the
  #     claim_token behavior so its final tag is SM_READY_UNMERGED -> exit 4, avoiding the
  #     unrelated batch self-merge violation an SM_DONE_MERGED stub would trip.)
  log_dir="$t/run7d1"; mkdir -p "$log_dir"
  rc=0; PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok "$0" --task-id bdef1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" >/dev/null 2>"$t/run7d1.err" || rc=$?
  [ "$rc" = 0 ] || { echo "FAIL: budget-defaults solo run exit ($rc)"; fails=1; }
  grep -q 'max-checker-rounds: 6$' "$log_dir/sm-bdef1.prompt" || { echo "FAIL: default --max-checker-rounds (6) not rendered into the solo prompt"; fails=1; }
  grep -Eq 'budget-usd: +15\.00$' "$log_dir/sm-bdef1.prompt" || { echo "FAIL: default --budget-usd (15.00) not rendered into the solo prompt"; fails=1; }
  grep -qF -- '--phase checker_round --still-achievable no --note budget-exceeded' "$log_dir/sm-bdef1.prompt" || { echo "FAIL: solo BUDGET CONTRACT record line not fully substituted"; fails=1; }
  log_dir="$t/run7d2"; mkdir -p "$log_dir"
  rc=0; PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=claim_token "$0" --task-id bovr2 --mode batch --batch-id bb2 --max-checker-rounds 3 --budget-usd 22.50 --repo "$repo_dir" --log-dir "$log_dir" >/dev/null 2>"$t/run7d2.err" || rc=$?
  [ "$rc" = 4 ] || { echo "FAIL: budget-override batch run exit ($rc, want 4 for SM_READY_UNMERGED)"; fails=1; }
  grep -q 'max-checker-rounds: 3$' "$log_dir/sm-bovr2.prompt" || { echo "FAIL: override --max-checker-rounds (3) not rendered into the batch prompt"; fails=1; }
  grep -Eq 'budget-usd: +22\.50$' "$log_dir/sm-bovr2.prompt" || { echo "FAIL: override --budget-usd (22.50) not rendered into the batch prompt"; fails=1; }
  grep -qF -- '--phase checker_round --batch-id bb2 --still-achievable no --note budget-exceeded' "$log_dir/sm-bovr2.prompt" || { echo "FAIL: batch BUDGET CONTRACT record line not fully substituted"; fails=1; }
  log_dir="$t/run7d3"; mkdir -p "$log_dir"
  rc=0; PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok "$0" --task-id bunl3 --mode solo --max-checker-rounds 0 --budget-usd 0.00 --repo "$repo_dir" --log-dir "$log_dir" >/dev/null 2>"$t/run7d3.err" || rc=$?
  [ "$rc" = 0 ] || { echo "FAIL: budget-unlimited solo run exit ($rc)"; fails=1; }
  grep -q 'max-checker-rounds: unlimited$' "$log_dir/sm-bunl3.prompt" || { echo "FAIL: --max-checker-rounds 0 must render as the literal word 'unlimited'"; fails=1; }
  grep -Eq 'budget-usd: +unlimited$' "$log_dir/sm-bunl3.prompt" || { echo "FAIL: --budget-usd 0.00 must render as the literal word 'unlimited'"; fails=1; }
  grep -Eq 'max-checker-rounds: +0' "$log_dir/sm-bunl3.prompt" && { echo "FAIL: 0 max-checker-rounds rendered as a bare 0 instead of 'unlimited'"; fails=1; }
  grep -Eq 'budget-usd: +0' "$log_dir/sm-bunl3.prompt" && { echo "FAIL: 0 budget-usd rendered as a bare 0 instead of 'unlimited'"; fails=1; }

  # 8) symlink refusal: a pre-existing symlink at the .prompt/.log/.result path must be refused, not
  #    followed -- a local attacker pre-creating one must never get the victim file overwritten.
  log_dir="$t/run8"; mkdir -p "$log_dir"
  victim="$t/victim-prompt"; echo SENTINEL > "$victim"
  ln -s "$victim" "$log_dir/sm-symprompt.prompt"
  rc=0; PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok "$0" --task-id symprompt --mode solo --repo "$repo_dir" --log-dir "$log_dir" >/dev/null 2>"$t/run8.err" || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: pre-existing symlink at .prompt path should be refused with exit 2 ($rc)"; fails=1; }
  grep -qi 'symlink' "$t/run8.err" || { echo "FAIL: .prompt symlink refusal message missing"; fails=1; }
  [ "$(cat "$victim")" = "SENTINEL" ] || { echo "FAIL: victim file for .prompt symlink was overwritten"; fails=1; }

  log_dir="$t/run9"; mkdir -p "$log_dir"
  victim2="$t/victim-log"; echo SENTINEL2 > "$victim2"
  ln -s "$victim2" "$log_dir/sm-symlog.log"
  rc=0; PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok "$0" --task-id symlog --mode solo --repo "$repo_dir" --log-dir "$log_dir" >/dev/null 2>"$t/run9.err" || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: pre-existing symlink at .log path should be refused with exit 2 ($rc)"; fails=1; }
  grep -qi 'symlink' "$t/run9.err" || { echo "FAIL: .log symlink refusal message missing"; fails=1; }
  [ "$(cat "$victim2")" = "SENTINEL2" ] || { echo "FAIL: victim file for .log symlink was overwritten"; fails=1; }

  log_dir="$t/run10"; mkdir -p "$log_dir"
  victim3="$t/victim-result"; echo SENTINEL3 > "$victim3"
  ln -s "$victim3" "$log_dir/sm-symresult.result"
  rc=0; PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok "$0" --task-id symresult --mode solo --repo "$repo_dir" --log-dir "$log_dir" >/dev/null 2>"$t/run10.err" || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: pre-existing symlink at .result path should be refused with exit 2 ($rc)"; fails=1; }
  grep -qi 'symlink' "$t/run10.err" || { echo "FAIL: .result symlink refusal message missing"; fails=1; }
  [ "$(cat "$victim3")" = "SENTINEL3" ] || { echo "FAIL: victim file for .result symlink was overwritten"; fails=1; }

  # 8b) exclusive_open's OWN atomicity, distinct from tests 8-10 above: those only prove "refuses a
  #     symlink that already existed before the process started" -- a check-then-open implementation
  #     (`[ -e "$path" ] || : > "$path"`) would ALSO pass that. This races exclusive_open directly
  #     against a tight toggler for a bounded window, proving there is no separate stat-then-open gap
  #     at all, not merely a one-shot startup check.
  race_victim="$t/race_victim"; echo RACE_VICTIM_SENTINEL > "$race_victim"
  race_target="$t/race_target"
  (
    race_end=$((SECONDS + 2))
    while [ "$SECONDS" -lt "$race_end" ]; do
      ln -sf "$race_victim" "$race_target" 2>/dev/null
      rm -f "$race_target" 2>/dev/null
    done
  ) &
  race_togglerpid=$!
  race_iterations=0
  race_corrupted=0
  race_end=$((SECONDS + 2))
  { while [ "$SECONDS" -lt "$race_end" ]; do
    if exclusive_open "$race_target"; then
      printf 'owned-by-selfcheck\n' >&9
      exec 9>&-
    fi
    race_iterations=$((race_iterations + 1))
    if [ "$(cat "$race_victim")" != "RACE_VICTIM_SENTINEL" ]; then
      race_corrupted=1
      break
    fi
    rm -f "$race_target" 2>/dev/null
  done; } 2>/dev/null
  kill "$race_togglerpid" 2>/dev/null; wait "$race_togglerpid" 2>/dev/null
  [ "$race_corrupted" = 0 ] || { echo "FAIL: exclusive_open race test -- victim corrupted after $race_iterations iterations (TOCTOU reopened)"; fails=1; }
  [ "$race_iterations" -gt 20 ] || { echo "FAIL: exclusive_open race test ran suspiciously few iterations ($race_iterations) -- not a meaningful stress test"; fails=1; }

  # 8c/8d) PRODUCTION call-site regression guard, STATIC. An earlier dynamic (toggler-race) version
  #        of these two tests was tried and found unreliable: the window between exclusive_open's
  #        close and the production re-read is too narrow for a shell-script toggler (each cycle
  #        forks external rm/ln processes) to reliably win against bash's own fork latency for the
  #        claude -p case, and a LOST race looks observationally identical to a correct fix either
  #        way -- the checker measured a 2/3 catch rate for the prompt call site and effectively 0
  #        for the log call site. Racing wall-clock timing cannot be made reliably deterministic here
  #        without instrumenting the production code itself (out of scope -- this must test the real,
  #        unmodified script). A static source-text pin removes the timing dependency entirely: it
  #        fails on the EXACT reverted line every single time, with zero flakiness, which is exactly
  #        the property these two tests exist to guarantee.
  # Scoped to the PRODUCTION section only (after the --selfcheck block itself closes) via a stable
  # anchor -- otherwise this test's own pattern-argument lines (which necessarily contain the exact
  # strings being searched for) would always self-match in a whole-file grep, a false signal
  # independent of what the production code actually says.
  prod_start_line="$(grep -n '^task_id=""' "$0" | head -1 | cut -d: -f1)"
  prod_text="$(tail -n "+${prod_start_line}" "$0")"
  # shellcheck disable=SC2016 # literal grep -F patterns by design, no expansion wanted
  echo "$prod_text" | grep -qF 'command claude -p "$prompt_content" --dangerously-skip-permissions' \
    || { echo "FAIL: production claude -p call site no longer feeds the in-memory \$prompt_content variable"; fails=1; }
  # shellcheck disable=SC2016
  echo "$prod_text" | grep -qF 'claude -p "$(cat "$rendered_prompt_path")"' \
    && { echo "FAIL: production claude -p call site has regressed to re-reading rendered_prompt_path by name"; fails=1; }

  echo "$prod_text" | grep -qF "extracted=\"\$(printf '%s' \"\$claude_output\" | extract_result)\"" \
    || { echo "FAIL: production extraction call site no longer pipes the in-memory \$claude_output into extract_result"; fails=1; }
  # shellcheck disable=SC2016
  echo "$prod_text" | grep -qF 'extracted="$(extract_result "$log_file")"' \
    && { echo "FAIL: production extraction call site has regressed to re-reading log_file by name"; fails=1; }

  # 8e) context-hygiene pin: the auto-memory suppression export must stay in the production
  #     section -- batch-scale dispatch depends on it (rationale + empirical evidence in the
  #     comment above the export itself).
  # shellcheck disable=SC2016
  echo "$prod_text" | grep -qF 'export CLAUDE_CODE_DISABLE_AUTO_MEMORY=1' \
    || { echo "FAIL: production section no longer exports CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 (batch context hygiene)"; fails=1; }

  # 9) cross-invocation lock: two concurrent runs for the SAME task-id/log-dir must not cross-
  #    contaminate -- the second one fails fast instead of racing or reading the first one's artifacts.
  log_dir="$t/run11"; mkdir -p "$log_dir"
  ( PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=slow "$0" --task-id lockrace --mode solo --repo "$repo_dir" --log-dir "$log_dir" >"$t/run11a.out" 2>"$t/run11a.err"; echo $? > "$t/run11a.rc" ) &
  bgpid=$!
  sleep 0.3
  rc=0; PATH="$fakebin:$PATH" "$0" --task-id lockrace --mode solo --repo "$repo_dir" --log-dir "$log_dir" >"$t/run11b.out" 2>"$t/run11b.err" || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: concurrent second invocation should be refused with exit 2 (got $rc)"; fails=1; }
  grep -qi 'in flight' "$t/run11b.err" || { echo "FAIL: concurrent-run refusal message missing"; fails=1; }
  wait "$bgpid"
  [ "$(cat "$t/run11a.rc")" = "0" ] || { echo "FAIL: first (in-flight) invocation should have succeeded ($(cat "$t/run11a.rc"))"; fails=1; }

  # 10) command claude: an ambient exported `claude` shell function must never shadow the real/stub
  #     binary (this is the checker's own repro: export -f claude, then run; it must have no effect).
  # shellcheck disable=SC2329 # invoked indirectly, by name, inside the child "$0" process below
  claude() { echo HIJACKED; exit 99; }
  export -f claude
  log_dir="$t/run12"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=ok "$0" --task-id hijack1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run12.err")" || rc=$?
  unset -f claude
  [ "$rc" = 0 ] || { echo "FAIL: exported claude function hijacked the real invocation (exit $rc)"; fails=1; }
  echo "$out" | grep -q 'SM_DONE_MERGED:cafef00dcafef00dcafef00dcafef00dcafef00d' || { echo "FAIL: exported claude function hijacked the real invocation's output"; fails=1; }

  # 11) non-string .result must not crash extraction (isolated) -- treated as no usable result text.
  log3="$t/r3.log"
  printf '%s\n' '{"type":"system"}' '{"type":"result","result":{"nested":"object"}}' > "$log3"
  out3="$(extract_result "$log3" 2>"$t/r3.err")"; rc3=$?
  [ "$rc3" = 0 ] || { echo "FAIL: extract_result crashed on non-string .result (exit $rc3): $(cat "$t/r3.err")"; fails=1; }
  [ -z "$out3" ] || { echo "FAIL: extract_result should yield no text for a non-string .result, got: $out3"; fails=1; }

  # 12) same, end-to-end: a non-string .result in the real NDJSON stream must relay as "no usable
  #     tag" (exit 3), never crash the script with an uncaught Python traceback.
  log_dir="$t/run14"; mkdir -p "$log_dir"
  rc=0; PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=non_string_result "$0" --task-id nsr1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" >/dev/null 2>"$t/run14.err" || rc=$?
  [ "$rc" = 3 ] || { echo "FAIL: non-string .result end-to-end should exit 3 (no usable tag), got $rc: $(cat "$t/run14.err")"; fails=1; }
  grep -q 'Traceback' "$t/run14.err" && { echo "FAIL: non-string .result leaked a Python traceback (extraction crashed, exit 3 was coincidental, not graceful)"; fails=1; }

  # 13) full-sha discipline: a SM_DONE_MERGED/SM_READY_UNMERGED tag whose value is NOT a full 40-hex
  #     git SHA (the checker's own repro used an 8-char "cafef00d") must be treated the same as a
  #     malformed/no-usable-tag result -- exit 3, never relayed as a successful completion.
  log_dir="$t/run_shortsha1"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=short_sha_done "$0" --task-id shortsha1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run_shortsha1.err")" || rc=$?
  [ "$rc" = 3 ] || { echo "FAIL: non-full-sha SM_DONE_MERGED should be treated as malformed, exit 3 (got $rc)"; fails=1; }
  echo "$out" | grep -q '^malformed$' || { echo "FAIL: non-full-sha SM_DONE_MERGED not reported as malformed, got: $out"; fails=1; }

  log_dir="$t/run_shortsha2"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=short_sha_ready "$0" --task-id shortsha2 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run_shortsha2.err")" || rc=$?
  [ "$rc" = 3 ] || { echo "FAIL: non-full-sha SM_READY_UNMERGED should be treated as malformed, exit 3 (got $rc)"; fails=1; }
  echo "$out" | grep -q '^malformed$' || { echo "FAIL: non-full-sha SM_READY_UNMERGED not reported as malformed, got: $out"; fails=1; }

  # 14) Wave 4: SM_DONE_REPORT:<id> relays exit 6 for zero-diff spike/audit-only runs (solo & batch),
  #     rejects malformed report ids with spaces -> exit 3, and SM_AGENT_ROLE=maker refuses -> exit 2.
  log_dir="$t/run_rep1"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=done_report "$0" --task-id rep1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run_rep1.err")" || rc=$?
  [ "$rc" = 6 ] && [ "$out" = "SM_DONE_REPORT:spike-auth-01" ] || { echo "FAIL: SM_DONE_REPORT solo exit ($rc, want 6): $out"; fails=1; }
  log_dir="$t/run_rep2"; mkdir -p "$log_dir"
  rc=0; out="$(PATH="$fakebin:$PATH" FAKE_CLAUDE_BEHAVIOR=bad_done_report "$0" --task-id rep2 --mode solo --repo "$repo_dir" --log-dir "$log_dir" 2>"$t/run_rep2.err")" || rc=$?
  [ "$rc" = 3 ] && [ "$out" = "malformed" ] || { echo "FAIL: malformed SM_DONE_REPORT should exit 3, got ($rc): $out"; fails=1; }
  log_dir="$t/run_roleguard"; mkdir -p "$log_dir"
  rc=0; SM_AGENT_ROLE=maker PATH="$fakebin:$PATH" "$0" --task-id rg1 --mode solo --repo "$repo_dir" --log-dir "$log_dir" >/dev/null 2>&1 || rc=$?
  [ "$rc" = 2 ] || { echo "FAIL: SM_AGENT_ROLE=maker should refuse with exit 2, got $rc"; fails=1; }

  # --- drift tripwire: SKILL.md's own numbered/lettered step counts must still match the templates ---
  skill="$SCRIPT_DIR/../skills/secondmate/SKILL.md"
  solo_skill_n="$(sed -n '/^### Solo dispatch/,/^### Batch dispatch/p' "$skill" | grep -cE '^[0-9]+\. ')"
  batch_skill_n="$(sed -n '/^### Batch dispatch/,/^\*\*The dispatcher.s own role/p' "$skill" | grep -cE '^[a-d]\. \*\*')"
  solo_tmpl_n="$(grep -cE '^[0-9]+\. ' "$SCRIPT_DIR/spawn-sub-sup-prompt-solo.txt")"
  batch_tmpl_n="$(grep -cE '^[a-d]\. \*\*' "$SCRIPT_DIR/spawn-sub-sup-prompt-batch.txt")"
  [ "$solo_skill_n" = "$solo_tmpl_n" ] || { echo "FAIL: solo step count drift -- SKILL.md has $solo_skill_n, template has $solo_tmpl_n"; fails=1; }
  [ "$batch_skill_n" = "$batch_tmpl_n" ] || { echo "FAIL: batch step count drift -- SKILL.md has $batch_skill_n, template has $batch_tmpl_n"; fails=1; }

  rm -rf "$t"
  [ "$fails" = 0 ] && echo ok
  exit "$fails"
fi

task_id="" mode="" batch_id="" repo="$(pwd)" log_dir="/tmp" prompt_file_override=""
case "${SM_AGENT_ROLE:-}" in
  ""|supervisor) ;;
  maker|checker|researcher)
    echo "SPAWN-SUB-SUP: refused -- child session role '${SM_AGENT_ROLE}' cannot dispatch sub-supervisors" >&2
    exit 2
    ;;
  *)
    echo "SPAWN-SUB-SUP: invalid SM_AGENT_ROLE='${SM_AGENT_ROLE}' (want supervisor|maker|checker|researcher)" >&2
    exit 2
    ;;
esac

# Context hygiene for batch scale (10-25 concurrent tasks): suppress Claude Code's per-project
# auto-memory for this process tree. Auto-memory reads/writes ~/.claude/projects/<cwd-slug>/memory/
# MEMORY.md -- every supervisor (and every maker session its herdr calls spawn, via env
# inheritance) otherwise carries that machinery: a memory-survey preamble, periodic resync
# traffic, and reads of whatever a PREVIOUS session in the same worktree wrote (supervisors have
# been observed reading stale memory mid-loop instead of progressing the SOP). Verified
# empirically on claude 2.1.299: with this set, MEMORY.md mentions drop to 0 in the session
# transcript. The user-level CLAUDE.md (~/.claude/CLAUDE.md) still loads -- it cannot be dropped
# per-source without breaking OAuth (`--setting-sources project` -> 401, verified) -- so it is
# kept slim at the source instead. Never re-enable here: batch dispatch wants deterministic,
# identical per-task context, not per-cwd accumulated state.
export CLAUDE_CODE_DISABLE_AUTO_MEMORY=1
max_checker_rounds="6" budget_usd="15.00"
while [ $# -gt 0 ]; do
  case "$1" in
    --task-id) [ $# -ge 2 ] || { echo "--task-id requires a value" >&2; exit 2; }; task_id="$2"; shift 2;;
    --mode) [ $# -ge 2 ] || { echo "--mode requires a value" >&2; exit 2; }; mode="$2"; shift 2;;
    --batch-id) [ $# -ge 2 ] || { echo "--batch-id requires a value" >&2; exit 2; }; batch_id="$2"; shift 2;;
    --repo) [ $# -ge 2 ] || { echo "--repo requires a value" >&2; exit 2; }; repo="$2"; shift 2;;
    --log-dir) [ $# -ge 2 ] || { echo "--log-dir requires a value" >&2; exit 2; }; log_dir="$2"; shift 2;;
    --prompt-file) [ $# -ge 2 ] || { echo "--prompt-file requires a value" >&2; exit 2; }; prompt_file_override="$2"; shift 2;;
    --max-checker-rounds) [ $# -ge 2 ] || { echo "--max-checker-rounds requires a value" >&2; exit 2; }; max_checker_rounds="$2"; shift 2;;
    --budget-usd) [ $# -ge 2 ] || { echo "--budget-usd requires a value" >&2; exit 2; }; budget_usd="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

[ -n "$task_id" ] || { echo "need --task-id ID" >&2; exit 2; }
[ -n "$mode" ] || { echo "need --mode solo|batch" >&2; exit 2; }
case "$mode" in
  solo|batch) ;;
  *) echo "invalid --mode '$mode' (want solo|batch)" >&2; exit 2;;
esac
if [ "$mode" = "batch" ] && [ -z "$batch_id" ]; then
  echo "--mode batch requires --batch-id" >&2; exit 2
fi
if [ "$mode" = "solo" ] && [ -n "$batch_id" ]; then
  echo "--mode solo rejects --batch-id (contract mismatch: solo dispatch has no batch to correlate against)" >&2
  exit 2
fi

validate_id task-id "$task_id"
[ -n "$batch_id" ] && validate_id batch-id "$batch_id"
validate_nonneg_number max-checker-rounds "$max_checker_rounds"
validate_nonneg_number budget-usd "$budget_usd"

# Resolve the 0 sentinel for rendering: the prompt templates' BUDGET CONTRACT must carry the
# literal word "unlimited", never a bare 0 a sub-supervisor could misread as a cap of zero
# rounds / zero dollars. Real values render exactly as validated.
if value_is_zero "$max_checker_rounds"; then
  max_rounds_disp="unlimited"
else
  max_rounds_disp="$max_checker_rounds"
fi
if value_is_zero "$budget_usd"; then
  budget_usd_disp="unlimited"
else
  budget_usd_disp="$budget_usd"
fi

repo="$(cd "$repo" 2>/dev/null && pwd)" || { echo "no such --repo directory" >&2; exit 2; }
mkdir -p "$log_dir"
owner="sm-${task_id}"

# Cross-invocation guard: two concurrent runs for the SAME task-id/log-dir would otherwise share the
# exact same prompt/log/result paths, letting one read and relay the OTHER's claude output. Fail fast
# instead of racing. Released on every exit path via the trap below (success, crash, violation, etc).
lock_dir="${log_dir}/.sm-${task_id}.lock"
if ! mkdir "$lock_dir" 2>/dev/null; then
  echo "SPAWN-SUB-SUP: another spawn-sub-sup.sh invocation for task-id '$task_id' in --log-dir '$log_dir' appears to be in flight (lock dir exists: $lock_dir) -- refusing to risk cross-invocation artifact collision" >&2
  exit 2
fi
trap 'rmdir "$lock_dir" 2>/dev/null' EXIT

if [ -n "$prompt_file_override" ]; then
  template_file="$prompt_file_override"
else
  template_file="$SCRIPT_DIR/spawn-sub-sup-prompt-${mode}.txt"
fi
[ -f "$template_file" ] || { echo "template file not found: $template_file" >&2; exit 2; }
[ -r "$template_file" ] || { echo "template file not readable: $template_file -- refusing to launch claude with an empty/partial prompt" >&2; exit 2; }

# Render the prompt into a bash variable (never re-read from disk) -- this is the exact string later
# fed to `claude -p`, so there is no window after this point where an attacker could swap the on-disk
# .prompt artifact for a symlink to attacker-controlled content and have it silently re-trusted.
if ! prompt_content="$(render_prompt "$mode" "$task_id" "$owner" "$repo" "$batch_id" "$max_rounds_disp" "$budget_usd_disp" "$template_file")"; then
  echo "SPAWN-SUB-SUP: failed to read template file: $template_file (passed the earlier readability check but the actual read still failed -- deleted, permissions changed, or unmounted in between) -- refusing to launch claude with an empty/partial prompt" >&2
  exit 2
fi

rendered_prompt_path="${log_dir}/sm-${task_id}.prompt"
if ! exclusive_open "$rendered_prompt_path"; then
  echo "SPAWN-SUB-SUP: refusing to write -- a file or symlink already exists at: $rendered_prompt_path" >&2
  exit 2
fi
printf '%s' "$prompt_content" >&9
exec 9>&-

log_file="${log_dir}/sm-${task_id}.log"
result_file="${log_dir}/sm-${task_id}.result"
# Open log_file's fd now (before claude ever runs) so an unwritable/pre-existing-symlink log path is
# refused without wasting a real claude invocation -- but keep the fd open and write to it only AFTER
# claude's full output is captured below, so the actual persist-to-disk write still goes through this
# SAME already-open fd, never a second, path-based reopen.
if ! exclusive_open "$log_file"; then
  echo "SPAWN-SUB-SUP: refusing to write -- a file or symlink already exists at: $log_file" >&2
  exit 2
fi

# Capture claude's own exit status in the SAME if/then/else statement set -e would otherwise inspect
# (and here would also skip past under `set -e` with pipefail if written on a trailing line) --
# a nonzero/killed exit must be caught here, not lost by falling through to the lines below.
# `command claude` (not a bare `claude` call) bypasses shell function lookup -- an ambient/exported
# `claude` function can otherwise shadow the real binary (or, in --selfcheck, the synthetic stub).
# Captured into a variable (not redirected to a file by path) so the result-tag extraction below can
# consume it directly, with no re-open of the log artifact's path after the fact.
if claude_output="$( ( cd "$repo" && command claude -p "$prompt_content" --dangerously-skip-permissions --output-format stream-json --verbose ) 2>&1 )"; then
  claude_rc=0
else
  claude_rc=$?
fi

printf '%s' "$claude_output" >&9
exec 9>&-

if [ "$claude_rc" -ne 0 ]; then
  echo "SPAWN-SUB-SUP: CLAUDE SUBPROCESS CRASHED OR WAS KILLED (exit $claude_rc) -- see $log_file. dispatch-report.py was NOT invoked." >&2
  exit 5
fi

# Extract directly from the in-memory claude_output (stdin mode), never by re-opening log_file by
# path -- the previous round's exclusive_open only guaranteed a race-free CREATE; a later re-open by
# name for the actual read would have thrown that guarantee away just as surely as skipping it.
extracted="$(printf '%s' "$claude_output" | extract_result)"

if ! exclusive_open "$result_file"; then
  echo "SPAWN-SUB-SUP: refusing to write -- a file or symlink already exists at: $result_file" >&2
  exit 2
fi
printf '%s' "$extracted" >&9
exec 9>&-

# Feed dispatch-report.py the in-memory extracted text directly (it already documents stdin support
# for this exact case), never a re-open of result_file by path -- the same re-read-by-path shape
# findings 1 and 2 (last round) closed for the prompt and the log applies identically here: a
# concurrent attacker could otherwise swap result_file for a symlink to attacker-controlled NDJSON
# between the exclusive_open write above and this read, turning a real SM_REFUSED into a relayed
# SM_DONE_MERGED.
if dispatch_out="$(printf '%s' "$extracted" | "$SCRIPT_DIR/dispatch-report.py")"; then
  dispatch_rc=0
else
  dispatch_rc=$?
fi

# Full-sha discipline: a SM_DONE_MERGED/SM_READY_UNMERGED tag whose value is NOT a full, standard
# git SHA (40 hex chars) is not a genuine completion signal -- treat it exactly like
# dispatch-report.py's own malformed/no-tag case ("malformed", exit 3), never relay it as success.
if [[ "$dispatch_out" == SM_DONE_MERGED:* || "$dispatch_out" == SM_READY_UNMERGED:* ]] \
   && [[ ! "$dispatch_out" =~ ^(SM_DONE_MERGED|SM_READY_UNMERGED):[0-9a-fA-F]{40}$ ]]; then
  dispatch_out="malformed"
  dispatch_rc=3
fi
if [[ "$dispatch_out" == SM_DONE_REPORT:* ]] \
   && [[ ! "$dispatch_out" =~ ^SM_DONE_REPORT:[A-Za-z0-9._/-]{1,200}$ ]]; then
  dispatch_out="malformed"
  dispatch_rc=3
fi

echo "$dispatch_out"

claim_line="$(printf '%s' "$extracted" | grep -m1 '^SM_CLAIM_TOKEN:' || true)"
[ -n "$claim_line" ] && echo "$claim_line"

final_rc="$dispatch_rc"
if [ "$mode" = "batch" ] && [[ "$dispatch_out" == SM_DONE_MERGED:* ]]; then
  violation_line="$(printf '%s' "$extracted" | grep -m1 '^SM_DONE_MERGED:' || true)"
  echo "SPAWN-SUB-SUP: BATCH SELF-MERGE CONTRACT VIOLATION -- a --mode batch sub-supervisor must stop at verify_gate_pass and emit SM_READY_UNMERGED, never merge/hold itself. Raw tag: ${violation_line:-$dispatch_out}" >&2
  final_rc=2
fi

exit "$final_rc"
