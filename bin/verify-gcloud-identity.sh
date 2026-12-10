#!/usr/bin/env bash
# Log which account gcloud will use and, if EXPECTED_GCLOUD_ACCOUNT is set, fail unless it matches.
# CLOUDSDK_CONFIG is the per-run isolated dir, so a leftover login from another job on a shared runner is not visible.
# On GCE gcloud then falls back to the VM metadata-server service account (documented gcloud behaviour). If gcloud
# reports NO account the check cannot confirm identity, so with an expected account set it fails closed.
# Never prints tokens. On success writes $CLOUDSDK_CONFIG/.sm-identity-verified, which sm-gcloud requires.
set -euo pipefail
: "${CLOUDSDK_CONFIG:?CLOUDSDK_CONFIG must point at the isolated gcloud directory}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
"$here/sm-gcloud" --check-config   # refuse (exit 1) before anything is read or written in a substituted dir
g() { SM_GCLOUD_PREVERIFY=1 "$here/sm-gcloud" "$@"; }
trim() { sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'; }
acct="$(g config get-value account 2>/dev/null | head -n1 | trim || true)"
[ "$acct" = '(unset)' ] && acct=""
[ -n "$acct" ] || acct="$(g auth list --format='value(account)' 2>/dev/null | head -n1 | trim || true)"
echo "gcloud account: ${acct:-(none reported)}"
expected="$(printf '%s' "${EXPECTED_GCLOUD_ACCOUNT:-}" | trim)"
if [ -z "$expected" ]; then
  echo 'No expected-gcloud-account configured: identity check skipped.'
elif [ "$acct" != "$expected" ]; then
  echo "ERROR: gcloud identity mismatch: expected '$expected' but gcloud reports '$acct'" >&2
  exit 1
fi
# Re-check the dir, then create the marker exclusively (noclobber = O_EXCL, never writes through a symlink).
"$here/sm-gcloud" --check-config
umask 077
m="$CLOUDSDK_CONFIG/.sm-identity-verified"
rm -f -- "$m"
( set -o noclobber; : > "$m" )
