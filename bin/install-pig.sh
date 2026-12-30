#!/usr/bin/env bash
# Install a PINNED PiG release: the archive's sha256 must match bin/pins/pig-<V>.sha256 BEFORE anything is extracted.
#   install-pig.sh --version V --pins-dir DIR --install-dir DIR [--archive PATH]
# --archive skips the download (tests/offline) but the hash is still verified. Fails closed (exit 2) on a missing pin
# file, a missing platform line, a hash mismatch, or an archive whose pig member is not a plain regular file.
# Bump procedure: docs/REFERENCE.md "Bumping pinned downloads".
set -euo pipefail
die() { echo "install-pig: $*" >&2; exit 2; }

sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

if [ "${1:-}" = "--selfcheck" ]; then
  fails=0; t="$(mktemp -d)"; trap 'rm -rf "$t"' EXIT
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  case "$(uname -s)" in Linux) os=linux ;; Darwin) os=darwin ;; *) echo "SKIP: unsupported os"; exit 0 ;; esac
  case "$(uname -m)" in x86_64|amd64) arch=amd64 ;; aarch64|arm64) arch=arm64 ;; *) echo "SKIP: unsupported arch"; exit 0 ;; esac
  name="pig-9.9.9-$os-$arch"; mkdir -p "$t/src/$name" "$t/pins"
  printf '#!/bin/sh\necho fake-pig\n' > "$t/src/$name/pig"; chmod +x "$t/src/$name/pig"
  tar -C "$t/src" -czf "$t/$name.tar.gz" "$name"
  printf '%s  %s.tar.gz\n' "$(sha256 "$t/$name.tar.gz")" "$name" > "$t/pins/pig-9.9.9.sha256"
  "$here/install-pig.sh" --version 9.9.9 --pins-dir "$t/pins" --install-dir "$t/ok" --archive "$t/$name.tar.gz" >/dev/null 2>&1 && [ "$("$t/ok/pig")" = fake-pig ] || { echo "FAIL: good archive not installed"; fails=1; }
  zeros="0000000000000000000000000000000000000000000000000000000000000000"
  printf '%s  %s.tar.gz\n' "$zeros" "$name" > "$t/pins/pig-9.9.9.sha256"
  rc=0; "$here/install-pig.sh" --version 9.9.9 --pins-dir "$t/pins" --install-dir "$t/bad" --archive "$t/$name.tar.gz" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/bad" ]; } || { echo "FAIL: wrong hash accepted (rc $rc)"; fails=1; }
  rc=0; "$here/install-pig.sh" --version 9.9.8 --pins-dir "$t/pins" --install-dir "$t/nopin" --archive "$t/$name.tar.gz" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/nopin" ]; } || { echo "FAIL: missing pin accepted (rc $rc)"; fails=1; }
  # the shipped pin file must have a well-formed line for every supported platform
  [ "$(grep -Ec '^[0-9a-f]{64}  pig-[0-9.]+-(linux|darwin)-(amd64|arm64)\.tar\.gz$' "$here/pins/pig-0.7.0.sha256")" = 4 ] || { echo "FAIL: shipped pin file malformed"; fails=1; }
  [ "$fails" = 0 ] && echo "install-pig selfcheck OK" && exit 0; exit 1
fi

version="" pins="" dest="" archive=""
while [ $# -gt 0 ]; do
  case "$1" in
    --version) version="${2:-}"; shift 2 ;; --pins-dir) pins="${2:-}"; shift 2 ;;
    --install-dir) dest="${2:-}"; shift 2 ;; --archive) archive="${2:-}"; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -n "$version" ] && [ -n "$pins" ] && [ -n "$dest" ] || die "usage: --version V --pins-dir DIR --install-dir DIR [--archive PATH]"
printf '%s' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.]+)?$' || die "bad version: $version"
case "$(uname -s)" in Linux) os=linux ;; Darwin) os=darwin ;; *) die "unsupported OS: $(uname -s)" ;; esac
case "$(uname -m)" in x86_64|amd64) arch=amd64 ;; aarch64|arm64) arch=arm64 ;; *) die "unsupported arch: $(uname -m)" ;; esac
name="pig-$version-$os-$arch"
pinfile="$pins/pig-$version.sha256"
[ -f "$pinfile" ] || die "no pin file $pinfile (add it to the reviewed tools repo; see docs/REFERENCE.md)"
want="$(awk -v n="$name.tar.gz" '$2 == n { print $1 }' "$pinfile")"
[ "$(printf '%s\n' "$want" | grep -c .)" = 1 ] && printf '%s' "$want" | grep -Eq '^[0-9a-f]{64}$' || die "no (unique) sha256 pin for $name.tar.gz in $pinfile"

work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
if [ -z "$archive" ]; then
  archive="$work/$name.tar.gz"
  curl --proto =https --tlsv1.2 -fsSL --retry 3 -o "$archive" "https://github.com/Pi-in-Go/PiG/releases/download/v$version/$name.tar.gz"
fi
[ -f "$archive" ] || die "archive not found: $archive"
got="$(sha256 "$archive")"
[ "$got" = "$want" ] || die "sha256 mismatch for $name.tar.gz: pinned $want, got $got"

member="$name/pig"
listing="$(tar -tvzf "$archive" "$member")" || die "archive has no $member"
[ "$(printf '%s\n' "$listing" | grep -c .)" = 1 ] && [ "$(printf '%s' "$listing" | cut -c1)" = - ] || die "$member is not a single regular file (links are rejected)"
tar -xzf "$archive" -C "$work" "$member"
[ -f "$work/$member" ] && [ ! -L "$work/$member" ] || die "extracted $member is not a regular file"
mkdir -p "$dest"
install -m 0755 "$work/$member" "$dest/pig.new" && mv -f "$dest/pig.new" "$dest/pig"
echo "installed pig $version ($os-$arch, sha256 $got) to $dest/pig"
