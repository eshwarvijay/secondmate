#!/usr/bin/env bash
# Install a PINNED TruffleHog release: the archive's sha256 must match bin/pins/trufflehog-<V>.sha256
# BEFORE anything is listed, extracted, or executed.
#   install-trufflehog.sh --version V --pins-dir DIR --install-dir DIR [--archive PATH]
# --archive skips the download (tests/offline) and is copied into a private 0700 workdir before
# hashing (no TOCTOU). Fails closed (exit 2) on missing pin, missing platform line, hash mismatch,
# symlink archive, or non-regular trufflehog member.
set -euo pipefail
die() { echo "install-trufflehog: $*" >&2; exit 2; }

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

if [ "${1:-}" = "--selfcheck" ]; then
  fails=0; t="$(mktemp -d)"; chmod 0700 "$t"; trap 'rm -rf "$t"' EXIT
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  case "$(uname -s)" in Linux) os=linux ;; Darwin) os=darwin ;; *) echo "SKIP: unsupported os"; exit 0 ;; esac
  case "$(uname -m)" in x86_64|amd64) arch=amd64 ;; aarch64|arm64) arch=arm64 ;; *) echo "SKIP: unsupported arch"; exit 0 ;; esac
  name="trufflehog_9.9.9_${os}_${arch}"
  mkdir -p "$t/src" "$t/pins"
  printf '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "trufflehog 9.9.9"; else echo "fake-th"; fi\n' > "$t/src/trufflehog"
  chmod +x "$t/src/trufflehog"
  tar -C "$t/src" -czf "$t/$name.tar.gz" trufflehog
  printf '%s  %s.tar.gz\n' "$(sha256 "$t/$name.tar.gz")" "$name" > "$t/pins/trufflehog-9.9.9.sha256"
  "$here/install-trufflehog.sh" --version 9.9.9 --pins-dir "$t/pins" --install-dir "$t/ok" --archive "$t/$name.tar.gz" >/dev/null 2>&1 \
    && [ "$("$t/ok/trufflehog" --version)" = "trufflehog 9.9.9" ] || { echo "FAIL: good archive not installed"; fails=1; }
  zeros="0000000000000000000000000000000000000000000000000000000000000000"
  printf '%s  %s.tar.gz\n' "$zeros" "$name" > "$t/pins/trufflehog-9.9.9.sha256"
  rc=0; "$here/install-trufflehog.sh" --version 9.9.9 --pins-dir "$t/pins" --install-dir "$t/bad" --archive "$t/$name.tar.gz" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/bad" ]; } || { echo "FAIL: wrong hash accepted (rc $rc)"; fails=1; }
  rc=0; "$here/install-trufflehog.sh" --version 9.9.8 --pins-dir "$t/pins" --install-dir "$t/nopin" --archive "$t/$name.tar.gz" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/nopin" ]; } || { echo "FAIL: missing pin accepted (rc $rc)"; fails=1; }
  ln -s "$t/$name.tar.gz" "$t/link.tar.gz"
  rc=0; "$here/install-trufflehog.sh" --version 9.9.9 --pins-dir "$t/pins" --install-dir "$t/symlink" --archive "$t/link.tar.gz" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/symlink" ]; } || { echo "FAIL: symlink archive accepted (rc $rc)"; fails=1; }
  [ "$(grep -Ec '^[0-9a-f]{64}  trufflehog_[0-9.]+_(linux|darwin)_(amd64|arm64)\.tar\.gz$' "$here/pins/trufflehog-3.101.0.sha256")" = 4 ] \
    && [ "$(wc -l < "$here/pins/trufflehog-3.101.0.sha256" | tr -d ' ')" = 4 ] \
    || { echo "FAIL: shipped pin file malformed"; fails=1; }
  [ "$fails" = 0 ] && echo "install-trufflehog selfcheck OK" && exit 0
  exit 1
fi

version="" pins="" dest="" archive=""
while [ $# -gt 0 ]; do
  case "$1" in
    --version)     [ $# -ge 2 ] || die "--version requires a value"; version="$2"; shift 2 ;;
    --pins-dir)    [ $# -ge 2 ] || die "--pins-dir requires a value"; pins="$2"; shift 2 ;;
    --install-dir) [ $# -ge 2 ] || die "--install-dir requires a value"; dest="$2"; shift 2 ;;
    --archive)     [ $# -ge 2 ] || die "--archive requires a value"; archive="$2"; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -n "$version" ] && [ -n "$pins" ] && [ -n "$dest" ] || die "usage: --version V --pins-dir DIR --install-dir DIR [--archive PATH]"
case "$version" in *$'\n'*|*$'\r'*) die "bad version (contains newline)" ;; esac
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.]+)?$ ]] || die "bad version: $version"
case "$(uname -s)" in Linux) os=linux ;; Darwin) os=darwin ;; *) die "unsupported OS: $(uname -s)" ;; esac
case "$(uname -m)" in x86_64|amd64) arch=amd64 ;; aarch64|arm64) arch=arm64 ;; *) die "unsupported arch: $(uname -m)" ;; esac

name="trufflehog_${version}_${os}_${arch}.tar.gz"
pinfile="$pins/trufflehog-$version.sha256"
[ -f "$pinfile" ] && [ ! -L "$pinfile" ] || die "no pin file $pinfile (add it to the reviewed tools repo; see docs/REFERENCE.md)"
want="$(awk -v n="$name" '$2 == n { print $1 }' "$pinfile")"
[ "$(printf '%s\n' "$want" | grep -c .)" = 1 ] && printf '%s' "$want" | grep -Eq '^[0-9a-f]{64}$' \
  || die "no (unique) sha256 pin for $name in $pinfile"

work="$(mktemp -d)"; chmod 0700 "$work"; trap 'rm -rf "$work"' EXIT
staged_arc="$work/$name"
if [ -z "$archive" ]; then
  curl --proto '=https' --tlsv1.2 --proto-redir '=https' -fsSL --retry 3 \
    --connect-timeout 15 --max-time 300 --max-filesize 314572800 \
    -o "$staged_arc" "https://github.com/trufflesecurity/trufflehog/releases/download/v$version/$name"
else
  [ -f "$archive" ] && [ ! -L "$archive" ] || die "archive must be a plain regular file: $archive"
  cp -- "$archive" "$staged_arc"
fi
got="$(sha256 "$staged_arc")"
[ "$got" = "$want" ] || die "sha256 mismatch for $name: pinned $want, got $got"

member="trufflehog"
listing="$(tar -tvzf "$staged_arc" "$member" 2>/dev/null)" || die "archive has no $member"
[ "$(printf '%s\n' "$listing" | grep -c .)" = 1 ] && [ "$(printf '%s' "$listing" | cut -c1)" = - ] \
  || die "$member is not a single regular file (links are rejected)"
tar -xzf "$staged_arc" -C "$work" "$member"
[ -f "$work/$member" ] && [ ! -L "$work/$member" ] || die "extracted $member is not a regular file"
chmod 0755 "$work/$member"
reported="$("$work/$member" --version 2>&1 || true)"
printf '%s' "$reported" | grep -Eq '^trufflehog ' || die "extracted binary did not report trufflehog version (got: $reported)"

mkdir -p "$dest"
tmp_dest="$(mktemp "$dest/.trufflehog.new.XXXXXX")"
trap 'rm -rf "$work" "$tmp_dest"' EXIT
cp "$work/$member" "$tmp_dest"
chmod 0755 "$tmp_dest"
mv -f "$tmp_dest" "$dest/trufflehog"
echo "installed trufflehog $version (${os}_${arch}, sha256 $got) to $dest/trufflehog"
