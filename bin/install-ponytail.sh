#!/usr/bin/env bash
# Install a PINNED opencode-ponytail npm package (zero dependencies; NO npm, NO lifecycle script ever runs):
#   install-ponytail.sh --version V --pins-dir DIR --dest DIR [--tarball PATH]
# The registry tarball's sha512 SRI must equal bin/pins/ponytail-<V>.integrity BEFORE extraction. The tarball is then
# extracted to DEST/node_modules/opencode-ponytail. --tarball skips the download but is still verified. Exit 2 = refused.
set -euo pipefail
die() { echo "install-ponytail: $*" >&2; exit 2; }

sri() { python3 -c 'import base64,hashlib,sys;print("sha512-"+base64.b64encode(hashlib.sha512(open(sys.argv[1],"rb").read()).digest()).decode())' "$1"; }

if [ "${1:-}" = "--selfcheck" ]; then
  fails=0; t="$(mktemp -d)"; trap 'rm -rf "$t"' EXIT
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  mkdir -p "$t/good/package/skills/ponytail" "$t/pins"
  echo skill > "$t/good/package/skills/ponytail/SKILL.md"; tar -C "$t/good" -czf "$t/good.tgz" package
  sri "$t/good.tgz" > "$t/pins/ponytail-9.9.9.integrity"
  "$here/install-ponytail.sh" --version 9.9.9 --pins-dir "$t/pins" --dest "$t/ok" --tarball "$t/good.tgz" >/dev/null 2>&1 \
    && [ -f "$t/ok/node_modules/opencode-ponytail/skills/ponytail/SKILL.md" ] || { echo "FAIL: good tarball not installed"; fails=1; }
  echo "sha512-AAAA" > "$t/pins/ponytail-9.9.9.integrity"
  rc=0; "$here/install-ponytail.sh" --version 9.9.9 --pins-dir "$t/pins" --dest "$t/bad" --tarball "$t/good.tgz" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/bad" ]; } || { echo "FAIL: wrong integrity accepted (rc $rc)"; fails=1; }
  rc=0; "$here/install-ponytail.sh" --version 9.9.8 --pins-dir "$t/pins" --dest "$t/nopin" --tarball "$t/good.tgz" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/nopin" ]; } || { echo "FAIL: missing pin accepted (rc $rc)"; fails=1; }
  [ "$(grep -Ec '^sha512-[A-Za-z0-9+/]{86}==$' "$here/pins/ponytail-4.7.3.integrity")" = 1 ] || { echo "FAIL: shipped pin malformed"; fails=1; }
  [ "$fails" = 0 ] && echo "install-ponytail selfcheck OK" && exit 0; exit 1
fi

version="" pins="" dest="" tarball=""
while [ $# -gt 0 ]; do
  case "$1" in
    --version) version="${2:-}"; shift 2 ;; --pins-dir) pins="${2:-}"; shift 2 ;;
    --dest) dest="${2:-}"; shift 2 ;; --tarball) tarball="${2:-}"; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -n "$version" ] && [ -n "$pins" ] && [ -n "$dest" ] || die "usage: --version V --pins-dir DIR --dest DIR [--tarball PATH]"
printf '%s' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.]+)?$' || die "bad version: $version"
pinfile="$pins/ponytail-$version.integrity"
[ -f "$pinfile" ] || die "no pin file $pinfile (add it to the reviewed tools repo; see docs/REFERENCE.md)"
want="$(tr -d '[:space:]' < "$pinfile")"
printf '%s' "$want" | grep -Eq '^sha512-[A-Za-z0-9+/]+=*$' || die "malformed pin in $pinfile"

work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
if [ -z "$tarball" ]; then
  tarball="$work/pkg.tgz"
  curl --proto =https --tlsv1.2 -fsSL --retry 3 -o "$tarball" "https://registry.npmjs.org/opencode-ponytail/-/opencode-ponytail-$version.tgz"
fi
[ -f "$tarball" ] || die "tarball not found: $tarball"
got="$(sri "$tarball")"
[ "$got" = "$want" ] || die "integrity mismatch for opencode-ponytail@$version: pinned $want, got $got"

# Only plain files/dirs under package/, no absolute or .. components (no links of any kind).
names="$(tar -tzf "$tarball")" || die "unreadable tarball"
printf '%s\n' "$names" | grep -Evq '^package(/|$)' && die "entry outside package/"
printf '%s\n' "$names" | grep -Eq '(^|/)\.\.(/|$)' && die "path traversal entry"
tar -tvzf "$tarball" | cut -c1 | grep -Evq '^[-d]$' && die "non-regular entry (link/device) in tarball"
mkdir "$work/x"; tar -xzf "$tarball" -C "$work/x"
[ -f "$work/x/package/skills/ponytail/SKILL.md" ] || die "package has no skills/ponytail/SKILL.md"
mkdir -p "$dest/node_modules"; rm -rf "$dest/node_modules/opencode-ponytail"
mv "$work/x/package" "$dest/node_modules/opencode-ponytail"
echo "installed opencode-ponytail@$version ($got) to $dest/node_modules/opencode-ponytail"
