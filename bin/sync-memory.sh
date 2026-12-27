#!/usr/bin/env bash
# sync-memory.sh -- opt-in helper to convert Secondmate audit/ records, index them locally in
# funes, and push the current repository's traces to its per-repo remote (e.g., GCS).
#
# Opt-in: requires SM_FUNES_MEMORY=1 (or explicit --force) so legacy Secondmate setups stay
# 100% undisrupted. Invalid SM_FUNES_MEMORY values fail closed (exit 2).
#
# Usage:
#   SM_FUNES_MEMORY=1 bin/sync-memory.sh [--repo DIR] [--source git|worktree] [--ref REF]
#                                        [--local-only] [--yes] [--force]
set -euo pipefail
die() { echo "sync-memory: $*" >&2; exit "${2:-1}"; }

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="." source="git" ref="HEAD" local_only=0 yes_flag=0 force=0

while [ $# -gt 0 ]; do
  case "$1" in
    --repo)       [ $# -ge 2 ] || die "--repo requires a value" 2; repo="$2"; shift 2 ;;
    --source)     [ $# -ge 2 ] || die "--source requires a value" 2; source="$2"; shift 2 ;;
    --ref)        [ $# -ge 2 ] || die "--ref requires a value" 2; ref="$2"; shift 2 ;;
    --local-only) local_only=1; shift ;;
    --yes)        yes_flag=1; shift ;;
    --force)      force=1; shift ;;
    -h|--help)
      echo "usage: SM_FUNES_MEMORY=1 sync-memory.sh [--repo DIR] [--source git|worktree] [--ref REF] [--local-only] [--yes] [--force]"
      exit 0 ;;
    *) die "unknown argument: $1" 2 ;;
  esac
done

case "${SM_FUNES_MEMORY:-}" in
  ""|0)
    if [ "$force" -ne 1 ]; then
      echo "sync-memory: SM_FUNES_MEMORY is not enabled (set SM_FUNES_MEMORY=1 or pass --force); skipping." >&2
      exit 0
    fi ;;
  1) ;;
  *) die "invalid SM_FUNES_MEMORY='${SM_FUNES_MEMORY}' (expected unset, 0, or 1)" 2 ;;
esac

command -v funes >/dev/null 2>&1 || die "funes not found on PATH (run SM_FUNES_MEMORY=1 bin/doctor.sh --heal)"
funes config --help >/dev/null 2>&1 || die "installed funes lacks GCS/config support (run SM_FUNES_MEMORY=1 bin/doctor.sh --heal)"

summary="$(python3 -B "$script_dir/audit-to-funes.py" --repo "$repo" --source "$source" --ref "$ref" --json)"
out_dir="$(printf '%s' "$summary" | python3 -c 'import json,sys; print(json.load(sys.stdin)["out_dir"])')"
files="$(printf '%s' "$summary" | python3 -c 'import json,sys; print(json.load(sys.stdin)["files"])')"
echo "sync-memory: converted $files audit file(s) -> $out_dir"

if [ "$files" -gt 0 ]; then
  idx_args=(index "$out_dir")
  [ "$yes_flag" -eq 1 ] && idx_args+=(--yes)
  funes "${idx_args[@]}"
fi

if [ "$local_only" -eq 0 ]; then
  push_args=(push --current-repo)
  [ "$yes_flag" -eq 1 ] && push_args+=(--yes)
  (cd "$repo" && funes "${push_args[@]}")
fi
