#!/usr/bin/env bash
# Install a PINNED eshwarvijay/funes release binary (with GCS gs:// support):
#   install-funes.sh --version V --pins-dir DIR --install-dir DIR [--binary PATH]
# The raw binary's sha256 MUST equal the matching line in bin/pins/funes-<V>.sha256 BEFORE
# chmod +x or executing --version / config --help. --binary skips the download (tests/offline)
# and is copied into a private 0700 workdir before hashing (no TOCTOU). Fails closed (exit 2).
set -euo pipefail
die() { echo "install-funes: $*" >&2; exit 2; }

REPO="${SM_FUNES_REPO:-eshwarvijay/funes}"

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

platform_asset() {
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64|Linux-amd64)      echo "funes-x86_64-linux" ;;
    Linux-aarch64|Linux-arm64)     echo "funes-aarch64-linux" ;;
    Darwin-arm64|Darwin-aarch64)   echo "funes-arm64-apple-darwin" ;;
    Darwin-x86_64|Darwin-amd64)
      die "no prebuilt binary for Intel macOS (Darwin/x86_64) — build from source: https://github.com/$REPO#building-from-source" ;;
    *)
      die "unsupported platform: $(uname -s)/$(uname -m)" ;;
  esac
}

if [ "${1:-}" = "--selfcheck" ]; then
  fails=0; t="$(mktemp -d)"; chmod 0700 "$t"; trap 'rm -rf "$t"' EXIT
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64|Linux-amd64)      asset="funes-x86_64-linux" ;;
    Linux-aarch64|Linux-arm64)     asset="funes-aarch64-linux" ;;
    Darwin-arm64|Darwin-aarch64)   asset="funes-arm64-apple-darwin" ;;
    *) echo "SKIP: unsupported platform $(uname -s)/$(uname -m)"; exit 0 ;;
  esac
  mkdir -p "$t/pins"
  cat > "$t/good-bin" << 'EOF'
#!/bin/sh
if [ "$1" = "--version" ]; then echo "funes 9.9.9"; exit 0; fi
if [ "$1" = "config" ] && [ "$2" = "--help" ]; then echo "usage: funes config"; exit 0; fi
exit 1
EOF
  printf '%s  %s\n' "$(sha256 "$t/good-bin")" "$asset" > "$t/pins/funes-9.9.9.sha256"
  "$here/install-funes.sh" --version 9.9.9 --pins-dir "$t/pins" --install-dir "$t/ok" --binary "$t/good-bin" >/dev/null 2>&1 \
    && [ "$("$t/ok/funes" --version)" = "funes 9.9.9" ] || { echo "FAIL: good binary not installed"; fails=1; }

  # Tampered binary with wrong hash must NEVER be executed.
  cat > "$t/evil-bin" << EOF
#!/bin/sh
touch "$t/executed-marker"
echo "funes 9.9.9"
EOF
  chmod +x "$t/evil-bin"
  rc=0; "$here/install-funes.sh" --version 9.9.9 --pins-dir "$t/pins" --install-dir "$t/bad" --binary "$t/evil-bin" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/bad" ] && [ ! -e "$t/executed-marker" ]; } \
    || { echo "FAIL: tampered binary accepted or executed (rc $rc)"; fails=1; }

  # Missing pin file fails closed.
  rc=0; "$here/install-funes.sh" --version 9.9.8 --pins-dir "$t/pins" --install-dir "$t/nopin" --binary "$t/good-bin" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/nopin" ]; } || { echo "FAIL: missing pin accepted (rc $rc)"; fails=1; }

  # Symlink --binary fails closed.
  ln -s "$t/good-bin" "$t/link-bin"
  rc=0; "$here/install-funes.sh" --version 9.9.9 --pins-dir "$t/pins" --install-dir "$t/sym" --binary "$t/link-bin" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/sym" ]; } || { echo "FAIL: symlink binary accepted (rc $rc)"; fails=1; }

  # Upstream-like binary (missing `funes config --help`) fails closed even with matching hash.
  cat > "$t/upstream-bin" << 'EOF'
#!/bin/sh
if [ "$1" = "--version" ]; then echo "funes 9.9.9"; exit 0; fi
exit 2
EOF
  printf '%s  %s\n' "$(sha256 "$t/upstream-bin")" "$asset" > "$t/pins/funes-9.9.9.sha256"
  rc=0; "$here/install-funes.sh" --version 9.9.9 --pins-dir "$t/pins" --install-dir "$t/up" --binary "$t/upstream-bin" >/dev/null 2>&1 || rc=$?
  { [ "$rc" = 2 ] && [ ! -e "$t/up" ]; } || { echo "FAIL: non-GCS binary accepted (rc $rc)"; fails=1; }

  # Validate any shipped funes pin files have exactly 3 well-formed Unix platform lines (no extras).
  for pf in "$here"/pins/funes-*.sha256; do
    [ -e "$pf" ] || continue
    [ "$(grep -Ec '^[0-9a-f]{64}  funes-(x86_64-linux|aarch64-linux|arm64-apple-darwin)$' "$pf")" = 3 ] \
      && [ "$(wc -l < "$pf" | tr -d ' ')" = 3 ] \
      || { echo "FAIL: shipped pin file malformed: $pf"; fails=1; }
  done

  [ "$fails" = 0 ] && echo "install-funes selfcheck OK" && exit 0
  exit 1
fi

version="" pins="" dest="" binary=""
while [ $# -gt 0 ]; do
  case "$1" in
    --version)     [ $# -ge 2 ] || die "--version requires a value"; version="$2"; shift 2 ;;
    --pins-dir)    [ $# -ge 2 ] || die "--pins-dir requires a value"; pins="$2"; shift 2 ;;
    --install-dir) [ $# -ge 2 ] || die "--install-dir requires a value"; dest="$2"; shift 2 ;;
    --binary)      [ $# -ge 2 ] || die "--binary requires a value"; binary="$2"; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[ -n "$version" ] && [ -n "$pins" ] && [ -n "$dest" ] || die "usage: --version V --pins-dir DIR --install-dir DIR [--binary PATH]"
case "$version" in *$'\n'*|*$'\r'*) die "bad version (contains newline)" ;; esac
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "bad version: $version"
case "$REPO" in *$'\n'*|*$'\r'*) die "bad SM_FUNES_REPO (contains newline)" ;; esac
[[ "$REPO" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || die "bad SM_FUNES_REPO: $REPO"
repo_owner="${REPO%%/*}"; repo_name="${REPO#*/}"
{ [ "$repo_owner" != "." ] && [ "$repo_owner" != ".." ] && [ "$repo_name" != "." ] && [ "$repo_name" != ".." ]; } \
  || die "bad SM_FUNES_REPO (traversal segment): $REPO"

asset="$(platform_asset)"
pinfile="$pins/funes-$version.sha256"
[ -f "$pinfile" ] && [ ! -L "$pinfile" ] || die "no pin file $pinfile (add it to the reviewed tools repo; see docs/REFERENCE.md)"
want="$(awk -v n="$asset" '$2 == n { print $1 }' "$pinfile")"
[ "$(printf '%s\n' "$want" | grep -c .)" = 1 ] && printf '%s' "$want" | grep -Eq '^[0-9a-f]{64}$' \
  || die "no (unique) sha256 pin for $asset in $pinfile"

work="$(mktemp -d)"; chmod 0700 "$work"; trap 'rm -rf "$work"' EXIT
staged="$work/$asset"
if [ -z "$binary" ]; then
  curl --proto '=https' --tlsv1.2 --proto-redir '=https' -fsSL --retry 3 \
    --connect-timeout 15 --max-time 300 --max-filesize 262144000 \
    -o "$staged" "https://github.com/$REPO/releases/download/v$version/$asset"
else
  [ -f "$binary" ] && [ ! -L "$binary" ] || die "binary must be a plain regular file: $binary"
  cp -- "$binary" "$staged"
fi

# Verify SHA-256 STRICTLY BEFORE chmod +x or executing the binary.
chmod 0600 "$staged"
got="$(sha256 "$staged")"
[ "$got" = "$want" ] || die "sha256 mismatch for $asset: pinned $want, got $got"

chmod 0755 "$staged"
reported="$("$staged" --version 2>/dev/null || true)"
[ "$reported" = "funes $version" ] || die "$asset reported version '$reported', expected 'funes $version'"
"$staged" config --help >/dev/null 2>&1 || die "$asset lacks 'funes config' (GCS fork capability check failed)"

mkdir -p "$dest"
tmp_dest="$(mktemp "$dest/.funes.new.XXXXXX")"
trap 'rm -rf "$work" "$tmp_dest"' EXIT
cp "$staged" "$tmp_dest"
chmod 0755 "$tmp_dest"
mv -f "$tmp_dest" "$dest/funes"
echo "installed funes $version ($asset, sha256 $got) to $dest/funes"
