#!/usr/bin/env bash
# Build dist/penguink_<version>_all.deb
#   packaging/build-deb.sh
# Env: VERSION (default from server.py), MAINTAINER ("Name <email>"),
#      PY (a python that has mss installed; default: ./venv/bin/python, then python3)
set -euo pipefail
umask 022
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
VERSION="${VERSION:-$(sed -n 's/^__version__ = "\(.*\)"/\1/p' server.py)}"
MAINTAINER="${MAINTAINER:-frogstomp <ales.zurnal@gmail.com>}"
PY="${PY:-$( [ -x venv/bin/python ] && echo venv/bin/python || echo python3 )}"
PKG="penguink_${VERSION}_all"
STAGE="build/$PKG"

rm -rf "$STAGE"
install -d "$STAGE/DEBIAN" "$STAGE/usr/lib/penguink/static" "$STAGE/usr/lib/penguink/vendor" \
           "$STAGE/usr/bin" "$STAGE/usr/share/applications" \
           "$STAGE/usr/share/icons/hicolor/scalable/apps" "$STAGE/usr/share/icons/hicolor/scalable/status" "$STAGE/usr/lib/udev/rules.d" \
           "$STAGE/usr/lib/modules-load.d" "$STAGE/usr/share/doc/penguink"

# app
install -m 644 server.py wayland_capture.py tray.py "$STAGE/usr/lib/penguink/"
install -m 644 static/* "$STAGE/usr/lib/penguink/static/"

# mss (pure Python, MIT) is not in Ubuntu's archive: bundle it
MSS_DIR="$("$PY" -c 'import mss, os; print(os.path.dirname(mss.__file__))')"
cp -r "$MSS_DIR" "$STAGE/usr/lib/penguink/vendor/mss"
find "$STAGE/usr/lib/penguink" -name __pycache__ -prune -exec rm -rf {} +
MSS_LICENSE="$(ls "$MSS_DIR"/../mss-*.dist-info/licenses/* 2>/dev/null | head -n1 || true)"

# launcher, menu entry, icon, device permissions, module autoload
install -m 755 packaging/penguink "$STAGE/usr/bin/penguink"
install -m 755 packaging/penguink-tray "$STAGE/usr/bin/penguink-tray"
install -m 644 packaging/penguink.desktop "$STAGE/usr/share/applications/penguink.desktop"
install -m 644 static/icon.svg "$STAGE/usr/share/icons/hicolor/scalable/apps/penguink.svg"
install -m 644 static/penguink-symbolic.svg static/penguink-off-symbolic.svg "$STAGE/usr/share/icons/hicolor/scalable/status/"
install -m 644 packaging/60-penguink-uinput.rules "$STAGE/usr/lib/udev/rules.d/"
echo uinput > "$STAGE/usr/lib/modules-load.d/penguink.conf"
install -m 644 README.md "$STAGE/usr/share/doc/penguink/README.md"
install -m 644 docs/GUIDE.md "$STAGE/usr/share/doc/penguink/GUIDE.md"
{
  cat LICENSE
  echo
  echo "Penguink bundles python-mss ($("$PY" -c 'import mss; print(mss.__version__)')), MIT license:"
  echo
  [ -n "$MSS_LICENSE" ] && cat "$MSS_LICENSE"
} > "$STAGE/usr/share/doc/penguink/copyright"

cat > "$STAGE/DEBIAN/control" <<EOF
Package: penguink
Version: $VERSION
Section: graphics
Priority: optional
Architecture: all
Maintainer: $MAINTAINER
Homepage: https://github.com/AlesJelovcan/Penguink
Provides: penbridge
Conflicts: penbridge
Replaces: penbridge
Depends: python3 (>= 3.10), python3-aiohttp, python3-evdev, python3-pil, python3-gi,
 gir1.2-gstreamer-1.0, gir1.2-gst-plugins-base-1.0, gstreamer1.0-pipewire,
 gstreamer1.0-plugins-base, gstreamer1.0-plugins-good, xdg-desktop-portal, libx11-6, libxrandr2,
 python3-pyqt6, qt6-svg-plugins | libqt6svg6, python3-qrcode
Recommends: python3-numpy, libnotify-bin, openssl, gstreamer1.0-plugins-bad, gstreamer1.0-plugins-ugly,
 mesa-va-drivers
Suggests: adb
Installed-Size: $(du -sk "$STAGE" | cut -f1)
Description: use a tablet or phone with a pen as a Linux drawing tablet
 Penguink turns an iPad, Android tablet or phone into a pressure-sensitive pen
 tablet for Linux, over Wi-Fi or USB. The pen appears as a real tablet device
 (pressure, tilt, eraser, barrel button) in every app, on X11 and Wayland, and
 the screen is mirrored to the tablet with an instant local ink preview.
EOF

cat > "$STAGE/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = configure ]; then
  modprobe uinput 2>/dev/null || true
  if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules 2>/dev/null || true
    udevadm trigger --action=change --subsystem-match=misc --sysname-match=uinput 2>/dev/null || true
  fi
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database -q /usr/share/applications || true
  command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -f /usr/share/icons/hicolor || true
fi
exit 0
EOF
cat > "$STAGE/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = remove ] || [ "$1" = purge ]; then
  command -v udevadm >/dev/null 2>&1 && udevadm control --reload-rules 2>/dev/null || true
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database -q /usr/share/applications || true
fi
exit 0
EOF
chmod 755 "$STAGE/DEBIAN/postinst" "$STAGE/DEBIAN/postrm"

chmod -R u+rwX,go+rX,go-w "$STAGE"
mkdir -p dist
dpkg-deb --root-owner-group -Zxz --build "$STAGE" "dist/$PKG.deb" >/dev/null
echo "built dist/$PKG.deb"
