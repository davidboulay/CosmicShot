#!/usr/bin/env bash
# Build a CosmicShot package for Arch Linux (and CachyOS, EndeavourOS, ...).
# Output: dist/cosmicshot-<version>-1-any.pkg.tar.zst
#
# The version is read from cosmicshot/config.py (the single source of truth);
# the source tarball is staged from this checkout, like build-rpm.sh does.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VER="$(grep -oP 'VERSION\s*=\s*"\K[^"]+' "$SRC/cosmicshot/config.py" | head -1)"
[ -n "$VER" ] || { echo "Could not read VERSION from config.py" >&2; exit 1; }

PKG="cosmicshot"
command -v makepkg >/dev/null 2>&1 \
    || { echo "makepkg is not installed (this script needs an Arch-based system)" >&2; exit 1; }
echo "Building $PKG $VER for Arch ..."

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
sed "s/^pkgver=.*/pkgver=$VER/" "$SRC/packaging/arch/PKGBUILD" > "$STAGE/PKGBUILD"
tar -C "$SRC" -czf "$STAGE/$PKG-$VER.tar.gz" \
    --exclude=.git --exclude=dist --exclude='__pycache__' --exclude='*.pyc' \
    --transform "s,^\./,$PKG-$VER/," .

mkdir -p "$SRC/dist"
# --nodeps: the dependencies are only needed at run time (Pillow, used here for
# the icons, is one of them). The environment pins the output name and place.
(cd "$STAGE" && PKGDEST="$SRC/dist" PKGEXT=.pkg.tar.zst \
    PACKAGER="David Boulay <89959743+davidboulay@users.noreply.github.com>" makepkg --force --nodeps) \
    >"$STAGE/makepkg.log" 2>&1 || { cat "$STAGE/makepkg.log" >&2; exit 1; }
echo "Built: $SRC/dist/$PKG-$VER-1-any.pkg.tar.zst"
