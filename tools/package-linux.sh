#!/bin/sh
# Build the portable Linux release archive and its SHA-256 file.
# Usage: sh tools/package-linux.sh [output-dir]   (default: ../packages)
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
out=${1:-"$root/../packages"}
version=$(python3 -c "import sys; sys.path.insert(0, '$root'); import openobd; print(openobd.VERSION)")
for f in openobd/site/vendor/xterm.js openobd/site/vendor/addon-fit.js openobd/site/vendor/xterm.css; do
  [ -f "$root/$f" ] || { echo "Missing $f: run npm ci && npm run build" >&2; exit 1; }
done
stamp=$(date -u +%Y%m%dT%H%M%SZ)
name="openobd-$version-linux-r$stamp"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/$name" "$out"
(cd "$root" && tar --exclude='__pycache__' --exclude='*.pyc' -cf - README.md LICENSE openobd start-openobd start-openobd-desktop) \
  | (cd "$work/$name" && tar -xf -)
chmod -R go-rwx "$work/$name"
chmod 0755 "$work/$name/start-openobd" "$work/$name/start-openobd-desktop"
tar --sort=name --owner=0 --group=0 --numeric-owner -C "$work" -czf "$out/$name.tar.gz" "$name"
(cd "$out" && sha256sum "$name.tar.gz" > "$name.tar.gz.sha256")
echo "$out/$name.tar.gz"
cat "$out/$name.tar.gz.sha256"
