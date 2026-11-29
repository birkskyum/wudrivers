#!/usr/bin/env bash
set -euo pipefail

# Build a native Debian/Ubuntu .deb package from the checked-out repository.
# Usage: packaging/deb/build-deb.sh [VERSION] [OUTPUT_DIR]

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
VERSION=${1:-$(python3 -c "import sys; sys.path.insert(0, '$ROOT/src'); import wudrivers; print(wudrivers.__version__)")}
OUTDIR=${2:-"$ROOT/dist"}
mkdir -p "$OUTDIR"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

STAGE="$WORK/pkg"
SRC="$WORK/src"
mkdir -p "$STAGE/DEBIAN" "$STAGE/usr/share/doc/wudrivers" "$SRC"
cp -a "$ROOT/pyproject.toml" "$ROOT/LICENSE" "$ROOT/README.md" "$ROOT/src" "$SRC/"

# setuptools < 77 (e.g. Ubuntu 24.04 LTS) predates PEP 639 string project.license
if python3 -c "import setuptools; exit(0 if int(setuptools.__version__.split('.')[0]) < 77 else 1)"; then
  sed -i 's/^license = "MIT"$/license = { text = "MIT" }/' "$SRC/pyproject.toml"
fi

python3 -m build --wheel --no-isolation --outdir "$WORK/wheel" "$SRC"
python3 -m installer --prefix=/usr --destdir="$STAGE" "$WORK"/wheel/wudrivers-*.whl

# Debian/Ubuntu python3 imports from /usr/lib/python3/dist-packages across all Python 3.x
mkdir -p "$STAGE/usr/bin" "$STAGE/usr/lib/python3/dist-packages"
if [[ -d "$STAGE/usr/local/bin" ]]; then
  mv "$STAGE"/usr/local/bin/* "$STAGE/usr/bin/"
fi
for sp in \
  "$STAGE"/usr/local/lib/python3.*/dist-packages \
  "$STAGE"/usr/local/lib/python3.*/site-packages \
  "$STAGE"/usr/lib/python3.*/site-packages \
  "$STAGE"/usr/lib/python3.*/dist-packages; do
  if [[ -d $sp ]]; then
    cp -a "$sp"/. "$STAGE/usr/lib/python3/dist-packages/"
    rm -rf "$(dirname "$sp")"
  fi
done
rm -rf "$STAGE/usr/local"
find "$STAGE" -type d -name '__pycache__' -exec rm -rf {} +

install -Dm644 "$ROOT/LICENSE" "$STAGE/usr/share/doc/wudrivers/copyright"
install -Dm644 "$ROOT/README.md" "$STAGE/usr/share/doc/wudrivers/README.md"

INSTALLED_SIZE=$(du -sk "$STAGE/usr" | awk '{print $1}')

cat >"$STAGE/DEBIAN/control" <<EOF
Package: wudrivers
Version: ${VERSION}-1
Section: admin
Priority: optional
Architecture: all
Maintainer: Birk Skyum <birk.skyum@pm.me>
Depends: python3 (>= 3.11)
Recommends: cabextract, zstd
Installed-Size: ${INSTALLED_SIZE}
Homepage: https://github.com/birkskyum/wudrivers
Description: Download Windows Update driver bundles and install device-tree firmware
 Find and download the driver bundle a PC maker publishes on Windows Update,
 from Linux, and inspect, install, or retire missing device-tree firmware
 across Linux distributions without requiring a Windows installation.
EOF

OUT="$OUTDIR/wudrivers_${VERSION}-1_all.deb"
dpkg-deb --build --root-owner-group "$STAGE" "$OUT"
echo "Built $OUT"
