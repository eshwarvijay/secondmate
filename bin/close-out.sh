#!/usr/bin/env bash
# close-out.sh -- post-integration teardown for a finished maker/checker task.
#
# The SOP rule: after authorized integration, owned worktrees, branches, and
# claims are torn down. This script makes that rule mechanical and fail-closed
# so it holds no matter who ran the merge (supervisor or operator):
#   1. REFUSE if the task branch is not merged into the integration base.
#   2. Remove the task worktree (herdr workspace first so panes close, then
#      plain git worktree remove as fallback; never --force over a dirty tree).
#   3. Delete the merged task branch (plain -d, which refuses unmerged tips).
#   4. Release the task claim with its real token (claim-ledger refuses fakes).
# Nothing is destroyed before its merged/clean state is verified. Ledger records
# carry the audit weight; verdict files in the worktree are point-in-time
# evidence, not a reason to defer teardown.
#
#   close-out.sh --repo PATH --task-id ID --owner OWNER --token TOKEN
#                [--branch NAME] [--base REF] [--worktree PATH]
#                [--backend git|herdr] [--selfcheck] [--help]
#
# TEAM mode (SM_TEAM_MODE=1, opt-in): delegates to close-out-evidence.py, which is
# fail-closed on UNKNOWN evidence. --backend is REQUIRED there: `git` = headless
# (no Herdr query at all); `herdr` = structured Herdr workspace/pane ownership
# query (unavailable/malformed => UNKNOWN, never a git fallback). --base must be
# <remote>/<branch> and is freshly fetched (fetch failure => UNKNOWN). Exit codes:
# 0 done, 1 REFUSE, 2 usage, 3 UNKNOWN (nothing changed), 4 PARTIAL failure.
# Without SM_TEAM_MODE the legacy behavior below applies (--backend ignored).
# Exit 0 = everything torn down (or nothing left to tear down); exit 1 = REFUSE
# with every failing condition listed (mirrors verify-gate.sh reporting).

set -euo pipefail

# Absolute path to this script (selfcheck re-invokes it from a temp cwd).
SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"

repo=""
task_id=""
owner=""
token=""
branch=""
base="origin/main"
worktree=""
selfcheck=0
backend=""

while [ $# -gt 0 ]; do
    case "$1" in
        --repo) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; repo="$2"; shift 2;;
        --task-id) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; task_id="$2"; shift 2;;
        --owner) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; owner="$2"; shift 2;;
        --token) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; token="$2"; shift 2;;
        --branch) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; branch="$2"; shift 2;;
        --base) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; base="$2"; shift 2;;
        --worktree) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; worktree="$2"; shift 2;;
        --backend) [ $# -ge 2 ] || { echo "$1 requires a value" >&2; exit 2; }; backend="$2"; shift 2;;
        --help|-h) sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed '$d;s/^# \{0,1\}//'; exit 0;;
        --selfcheck) selfcheck=1; shift;;
        *) echo "unknown arg: $1" >&2; exit 2;;
    esac
done

# Reject an invalid team/memory mode before ANY other work (selfcheck or destructive legacy path).
case "${SM_TEAM_MODE:-}" in
    ""|0|1) ;;
    *) echo "invalid SM_TEAM_MODE='${SM_TEAM_MODE}'; want 0 or 1" >&2; exit 2;;
esac
case "${SM_FUNES_MEMORY:-}" in
    ""|0|1) ;;
    *) echo "invalid SM_FUNES_MEMORY='${SM_FUNES_MEMORY}'; want 0 or 1" >&2; exit 2;;
esac

_git() {
    env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE GIT_TERMINAL_PROMPT=0 \
        git -c core.fsmonitor=false -c core.hooksPath=/dev/null "$@"
}

failures=()
refuse() { failures+=("  - $1"); }

# --- selfcheck: hermetic fixture repo, proves fail-closed behavior -----------
if [ "$selfcheck" = "1" ]; then
    TMP=$(mktemp -d "${TMPDIR:-/tmp}/close-out-selfcheck.XXXXXX")
    trap 'rm -rf "$TMP"' EXIT
    # hermetic: mock herdr (empty workspace list), temp claim ledger; never touch live Herdr
    mkdir "$TMP/mockbin" && cat > "$TMP/mockbin/herdr" <<'MOCK'
#!/bin/sh
echo '{"id":"mock","result":{"type":"workspace_list","workspaces":[]}}'
MOCK
    chmod +x "$TMP/mockbin/herdr"
    export PATH="$TMP/mockbin:$PATH" SM_CLAIM_LEDGER="$TMP/claims.jsonl"
    unset SM_TEAM_MODE SM_FUNES_MEMORY
    cd "$TMP"
    git init -q base && cd base && git config user.email t@t && git config user.name t && git config receive.denyCurrentBranch ignore
    echo one > f && git add f && git commit -qm one
    cd "$TMP" && git clone -q base repo && cd repo
    git config user.email t@t && git config user.name t
    DB=$(git symbolic-ref --short HEAD)
    # merged branch + clean worktree -> teardown succeeds
    git checkout -qb sm/ok-task && echo two > g && git add g && git commit -qm two
    git push -q origin sm/ok-task
    git checkout -q "$DB" && git merge -q sm/ok-task && git push -q origin "$DB"
    git worktree add -q ../sm-ok-task sm/ok-task
    CL="$(dirname "$SCRIPT_PATH")/claim-ledger.py"
    python3 "$CL" claim --task-id ok-task --owner t >/dev/null 2>&1
    CTOK=$(python3 "$CL" token --task-id ok-task 2>/dev/null)
    [ -n "$CTOK" ] || { echo "SELFTEST FAIL: token subcommand returned nothing"; exit 1; }
    # wrong token: branch+worktree torn down, claim release REFUSED
    out=$(bash "$SCRIPT_PATH" --base "origin/$DB" --repo "$TMP/repo" --task-id ok-task --owner t --token wrong 2>&1) || true
    echo "$out" | grep -q "branch sm/ok-task deleted" || { echo "SELFTEST FAIL: merged branch not deleted"; echo "$out"; exit 1; }
    [ ! -d "$TMP/sm-ok-task" ] || { echo "SELFTEST FAIL: worktree dir still exists"; exit 1; }
    echo "$out" | grep -q "claim ok-task release failed" || { echo "SELFTEST FAIL: wrong token accepted"; echo "$out"; exit 1; }
    # right token: claim released, exit 0
    out=$(bash "$SCRIPT_PATH" --base "origin/$DB" --repo "$TMP/repo" --task-id ok-task --owner t --token "$CTOK" 2>&1) || { echo "SELFTEST FAIL: clean close-out nonzero"; echo "$out"; exit 1; }
    echo "$out" | grep -q "claim ok-task released" || { echo "SELFTEST FAIL: right token not released"; echo "$out"; exit 1; }
    # unmerged branch -> REFUSE, branch/worktree/claim all survive
    git checkout -qb sm/wip-task && echo three > h && git add h && git commit -qm three
    git checkout -q "$DB"
    git worktree add -q ../sm-wip-task sm/wip-task
    set +e
    out=$(bash "$SCRIPT_PATH" --base "origin/$DB" --repo "$TMP/repo" --task-id wip-task --owner t --token t 2>&1); rc=$?
    set -e
    [ "$rc" -ne 0 ] || { echo "SELFTEST FAIL: unmerged branch was not refused"; exit 1; }
    echo "$out" | grep -q "REFUSE" || { echo "SELFTEST FAIL: no REFUSE on unmerged"; exit 1; }
    echo "$out" | grep -q "claim wip-task: kept (branch unmerged)" || { echo "SELFTEST FAIL: claim released or missing on unmerged"; echo "$out"; exit 1; }
    git show-ref --verify --quiet refs/heads/sm/wip-task || { echo "SELFTEST FAIL: unmerged branch destroyed"; exit 1; }
    [ -d "$TMP/sm-wip-task" ] || { echo "SELFTEST FAIL: unmerged worktree destroyed"; exit 1; }
    # dirty worktree -> REFUSE destruction, branch handling still reported
    echo dirty >> "$TMP/sm-wip-task/h" || true
    out=$(bash "$SCRIPT_PATH" --base "origin/$DB" --repo "$TMP/repo" --task-id wip-task --owner t --token t 2>&1) || true
    echo "$out" | grep -q "dirty" || { echo "SELFTEST FAIL: dirty worktree removed or unreported"; exit 1; }
    # TEAM mode: backend required; stale (unreachable) remote => UNKNOWN (3), nothing deleted
    set +e
    out=$(SM_TEAM_MODE=1 bash "$SCRIPT_PATH" --base "origin/$DB" --repo "$TMP/repo" --task-id wip-task --owner t --token t 2>&1); rc=$?
    [ "$rc" -eq 2 ] || { echo "SELFTEST FAIL: team mode without --backend not rejected"; exit 1; }
    git remote set-url origin "$TMP/nonexistent"
    out=$(SM_TEAM_MODE=1 bash "$SCRIPT_PATH" --base "origin/$DB" --repo "$TMP/repo" --task-id wip-task --owner t --token t --backend git 2>&1); rc=$?
    set -e
    [ "$rc" -eq 3 ] || { echo "SELFTEST FAIL: stale fetch not UNKNOWN"; echo "$out"; exit 1; }
    git show-ref --verify --quiet refs/heads/sm/wip-task || { echo "SELFTEST FAIL: branch destroyed on UNKNOWN"; exit 1; }
    # Invalid SM_FUNES_MEMORY rejected before git; format specifiers in branch name never crash printf
    set +e
    out=$(SM_FUNES_MEMORY=bogus bash "$SCRIPT_PATH" --repo "$TMP/repo" --task-id wip-task --owner t --token t 2>&1); rc=$?
    [ "$rc" -eq 2 ] || { echo "SELFTEST FAIL: invalid SM_FUNES_MEMORY not exit 2 (rc=$rc)"; exit 1; }
    git checkout -qb "sm/fmt%s%ntask" && echo fmt > fmt.txt && git add fmt.txt && git commit -qm fmt && git checkout -q "$DB"
    out=$(bash "$SCRIPT_PATH" --base "origin/$DB" --repo "$TMP/repo" --task-id fmt --branch "sm/fmt%s%ntask" --owner t --token t 2>&1); rc=$?
    set -e
    [ "$rc" -eq 1 ] && echo "$out" | grep -qF "sm/fmt%s%ntask" || { echo "SELFTEST FAIL: format string in branch broke refuse output"; echo "$out"; exit 1; }
    echo "ok"
    exit 0
fi

# --- TEAM mode: fail-closed evidence engine (opt-in) ------------------------
if [ "${SM_TEAM_MODE:-}" = "1" ]; then
    [ -n "$backend" ] || { echo "TEAM mode requires --backend git|herdr" >&2; exit 2; }
    case "$backend" in git|herdr) ;; *) echo "invalid --backend: $backend" >&2; exit 2;; esac
    [ -n "$repo" ] && [ -n "$task_id" ] && [ -n "$owner" ] && [ -n "$token" ] || { echo "--repo --task-id --owner --token are required" >&2; exit 2; }
    set -- --repo "$repo" --task-id "$task_id" --owner "$owner" --token "$token" --base "$base" --backend "$backend"
    [ -z "$branch" ] || set -- "$@" --branch "$branch"
    [ -z "$worktree" ] || set -- "$@" --worktree "$worktree"
    exec python3 "$(dirname "$SCRIPT_PATH")/close-out-evidence.py" "$@"
fi

# --- arg validation ----------------------------------------------------------
[ -n "$repo" ] || { echo "--repo is required" >&2; exit 2; }
[ -n "$task_id" ] || { echo "--task-id is required" >&2; exit 2; }
[ -n "$owner" ] || { echo "--owner is required" >&2; exit 2; }
[ -n "$token" ] || { echo "--token is required" >&2; exit 2; }
[ -d "$repo/.git" ] || [ -d "$repo" ] || { echo "repo not found: $repo" >&2; exit 2; }
[ -z "$branch" ] && branch="sm/${task_id}"
if [ -n "$worktree" ] && [[ "$worktree" != /* ]]; then
    worktree="$PWD/$worktree"
fi

cd -- "$repo"
repo_abs="$PWD"
_git fetch -q origin 2>/dev/null || echo "note: could not fetch origin (continuing with local refs)"

# --- step 1: branch merged? ---------------------------------------------------
branch_exists=0
_git show-ref --verify --quiet "refs/heads/${branch}" && branch_exists=1
merged=1
if [ "$branch_exists" = "1" ]; then
    if ! _git merge-base --is-ancestor "$branch" "$base" 2>/dev/null; then
        merged=0
        refuse "branch ${branch} is not merged into ${base} -- refusing teardown (merge it or delete it deliberately)"
    fi
else
    echo "branch ${branch}: not present (already gone)"
fi

# --- step 2: worktree ----------------------------------------------------------
# Discover the worktree for this branch (or honor --worktree). herdr-managed
# checkouts are removed via `herdr worktree remove` so panes close with them.
wt_path="$worktree"
if [ -z "$wt_path" ] && [ "$branch_exists" = "1" ]; then
    wt_path=$(_git worktree list --porcelain -z 2>/dev/null | TARGET_REF="refs/heads/${branch}" python3 -B -c '
import os, sys
target = os.environ["TARGET_REF"]
raw = sys.stdin.buffer.read().decode("utf-8", errors="surrogateescape")
cur_wt = ""
for rec in raw.split("\0"):
    if rec == "":
        cur_wt = ""
        continue
    k, _, v = rec.partition(" ")
    if k == "worktree":
        cur_wt = v
    elif k == "branch" and v == target and cur_wt:
        sys.stdout.write(cur_wt)
        break
' 2>/dev/null || true)
fi
if [ -n "$wt_path" ] && [ -d "$wt_path" ]; then
    if [ -n "$(_git -C "$wt_path" status --porcelain 2>/dev/null)" ]; then
        refuse "worktree ${wt_path} is dirty -- refusing removal (bank or discard the diff first)"
    elif [ "$merged" = "1" ]; then
        if [ "${SM_FUNES_MEMORY:-}" != "0" ]; then
            PYTHONDONTWRITEBYTECODE=1 python3 -B "$(dirname "$SCRIPT_PATH")/preserve-worktree-traces.py" \
                --repo "$repo_abs" --worktree "$wt_path" >/dev/null \
                || echo "WARNING: preserve-worktree-traces failed for ${wt_path} (continuing teardown)" >&2
        fi
        # Harvest optional maker deferred out-of-scope observations (<wt>/.secondmate/deferred.md)
        # into <git-common-dir>/secondmate-deferred/<task-id>.md before worktree removal.
        if [ -f "$wt_path/.secondmate/deferred.md" ] && [ ! -L "$wt_path" ] && [ ! -L "$wt_path/.secondmate" ] && [ ! -L "$wt_path/.secondmate/deferred.md" ]; then
            WT_PATH="$wt_path" REPO_ABS="$repo_abs" TASK_ID="$task_id" PYTHONDONTWRITEBYTECODE=1 python3 -B -c '
import os, re, stat, subprocess, sys
sys.dont_write_bytecode = True
tid = os.environ.get("TASK_ID", "")
wt = os.environ.get("WT_PATH", "")
repo = os.environ.get("REPO_ABS", "")
if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tid):
    src = os.path.join(wt, ".secondmate", "deferred.md")
    lst = os.lstat(src)
    if stat.S_ISREG(lst.st_mode) and not stat.S_ISLNK(lst.st_mode):
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(src, flags)
        try:
            fst = os.fstat(fd)
            if stat.S_ISREG(fst.st_mode) and (fst.st_dev, fst.st_ino) == (lst.st_dev, lst.st_ino):
                chunks = []
                tot = 0
                while tot <= 65536:
                    buf = os.read(fd, 65537 - tot)
                    if not buf:
                        break
                    chunks.append(buf)
                    tot += len(buf)
                data = b"".join(chunks)
            else:
                data = b""
        finally:
            os.close(fd)
        if 0 < len(data) <= 65536 and b"\x00" not in data:
            p = subprocess.run(["git", "-C", repo, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "rev-parse", "--git-common-dir"], capture_output=True, text=True)
            if p.returncode == 0 and p.stdout.strip():
                cdir = p.stdout.strip()
                if not os.path.isabs(cdir):
                    cdir = os.path.join(repo, cdir)
                cdir = os.path.realpath(cdir)
                ddir = os.path.join(cdir, "secondmate-deferred")
                if not os.path.islink(ddir):
                    os.makedirs(ddir, mode=0o700, exist_ok=True)
                    dst = os.path.join(ddir, tid + ".md")
                    if not os.path.islink(dst):
                        tmp = os.path.join(ddir, f".tmp-{os.getpid()}-{tid}.md")
                        wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
                        try:
                            os.write(wfd, data)
                        finally:
                            os.close(wfd)
                        os.replace(tmp, dst)
' 2>/dev/null || echo "WARNING: deferred observations harvest failed for ${wt_path} (continuing teardown)" >&2
        fi
        ws_id=$(herdr workspace list 2>/dev/null | WT_PATH="$wt_path" python3 -B -c "
import sys, json, os
try:
    o = json.load(sys.stdin)
    for w in o.get('result', {}).get('workspaces', []):
        if (w.get('worktree') or {}).get('checkout_path') == os.environ['WT_PATH']:
            print(w.get('workspace_id')); break
except Exception:
    pass" 2>/dev/null || true)
        if [ -n "$ws_id" ]; then
            if herdr worktree remove --workspace "$ws_id" >/dev/null 2>&1; then
                echo "worktree ${wt_path}: removed via herdr workspace ${ws_id} (panes closed)"
            else
                refuse "herdr worktree remove --workspace ${ws_id} failed -- falling back refused for safety"
            fi
        else
            if _git worktree remove "$wt_path" >/dev/null 2>&1; then
                echo "worktree ${wt_path}: removed"
            else
                refuse "git worktree remove ${wt_path} failed (no herdr workspace found)"
            fi
        fi
    else
        echo "worktree ${wt_path}: kept (branch unmerged)"
    fi
else
    echo "worktree: none present"
fi

# --- step 3: branch deletion ---------------------------------------------------
if [ "$branch_exists" = "1" ]; then
    if [ "$merged" = "1" ]; then
        if _git branch -d "$branch" >/dev/null 2>&1; then
            echo "branch ${branch} deleted"
        else
            refuse "git branch -d ${branch} failed"
        fi
    else
        echo "branch ${branch}: kept (unmerged)"
    fi
fi

# --- step 4: claim release ------------------------------------------------------
# claim-ledger.py ships next to this script (harness repo) but resolves the
# ledger per the target repo's git-common-dir, so run it from the repo cwd.
# An unmerged branch keeps the claim open: the task is still owned work.
SCRIPT_DIR="$(dirname "$SCRIPT_PATH")"
if [ "$merged" = "0" ]; then
    echo "claim ${task_id}: kept (branch unmerged)"
elif python3 -B "$SCRIPT_DIR/claim-ledger.py" release --task-id "$task_id" --owner "$owner" --token "$token" >/dev/null 2>&1; then
    echo "claim ${task_id} released"
else
    # already-released or wrong token: distinguish instead of failing blind
    if python3 -B "$SCRIPT_DIR/claim-ledger.py" status 2>/dev/null | grep -qF "[${task_id}] owner="; then
        refuse "claim ${task_id} release failed (token mismatch? steal only with a human reason)"
    else
        echo "claim ${task_id}: not open (already released or never claimed)"
    fi
fi

# --- verdict ---------------------------------------------------------------------
if [ "${#failures[@]}" -gt 0 ]; then
    echo "REFUSE:" >&2
    printf '%s\n' "${failures[@]}" >&2
    exit 1
fi
if [ "${SM_FUNES_MEMORY:-}" != "0" ] && [ "${SM_FUNES_AUTO_SYNC:-}" != "0" ] && [ -f "$SCRIPT_DIR/auto-sync-memory.py" ]; then
    PYTHONDONTWRITEBYTECODE=1 python3 -B -S "$SCRIPT_DIR/auto-sync-memory.py" \
        --trigger close-out --repo "$repo_abs" >/dev/null 2>&1 || true
fi
echo "close-out complete: ${task_id} (branch ${branch}, base ${base})"
