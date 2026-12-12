#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(sed -n 's/^VERSION = "\([^"]*\)"/\1/p' "$ROOT/app/stickfix.py")"
STAGE="$ROOT/dist/stickfix_"${VERSION}"_all"
rm -rf "$STAGE"
mkdir -p "$STAGE/DEBIAN" "$STAGE/usr/lib/udev/rules.d" "$STAGE/usr/lib/modules-load.d" "$STAGE/usr/lib/stickfix" "$STAGE/usr/bin" "$STAGE/usr/share/applications" "$STAGE/usr/share/icons/hicolor/scalable/apps" "$STAGE/usr/share/doc/stickfix"
cat > "$STAGE/DEBIAN/control" <<EOF
Package: stickfix
Version: $VERSION
Architecture: all
Maintainer: StickFix contributors <noreply@github.com>
Depends: python3, python3-gi, gir1.2-gtk-3.0
Section: utils
Priority: optional
Description: Linux game-controller drift diagnostics
 Lightweight GTK application for inspecting controller stick axes and measuring drift.
EOF
install -m 0644 "$ROOT/app/stickfix.py" "$STAGE/usr/lib/stickfix/stickfix.py"
install -m 0644 "$ROOT/app/dualsense_calibration.py" "$STAGE/usr/lib/stickfix/dualsense_calibration.py"
install -m 0644 "$ROOT/app/hardware_wizard.py" "$STAGE/usr/lib/stickfix/hardware_wizard.py"
install -m 0644 "$ROOT/app/dualsense_rumble.py" "$STAGE/usr/lib/stickfix/dualsense_rumble.py"
install -m 0644 "$ROOT/app/drift_history.py" "$STAGE/usr/lib/stickfix/drift_history.py"
install -m 0644 "$ROOT/packaging/70-stickfix-dualsense.rules" "$STAGE/usr/lib/udev/rules.d/70-stickfix-dualsense.rules"
install -m 0644 "$ROOT/packaging/71-stickfix-uinput.rules" "$STAGE/usr/lib/udev/rules.d/71-stickfix-uinput.rules"
install -m 0644 "$ROOT/packaging/stickfix-uinput.conf" "$STAGE/usr/lib/modules-load.d/stickfix-uinput.conf"
cat > "$STAGE/DEBIAN/postinst" <<'POSTINST'
#!/bin/sh
set -e
if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules || true
fi
if command -v modprobe >/dev/null 2>&1; then
    modprobe uinput || true
fi
if command -v udevadm >/dev/null 2>&1; then
    udevadm trigger --action=add --subsystem-match=misc --sysname-match=uinput || true
fi
exit 0
POSTINST
chmod 0755 "$STAGE/DEBIAN/postinst"
install -m 0755 "$ROOT/packaging/stickfix-launcher.sh" "$STAGE/usr/bin/stickfix"
install -m 0644 "$ROOT/packaging/io.github.yoshi507.StickFix.desktop" "$STAGE/usr/share/applications/io.github.yoshi507.StickFix.desktop"
install -m 0644 "$ROOT/packaging/io.github.yoshi507.StickFix.svg" "$STAGE/usr/share/icons/hicolor/scalable/apps/io.github.yoshi507.StickFix.svg"
install -m 0644 "$ROOT/LICENSE" "$STAGE/usr/share/doc/stickfix/copyright"
mkdir -p "$ROOT/dist"
dpkg-deb --root-owner-group --build "$STAGE" "$ROOT/dist/stickfix_"${VERSION}"_all.deb"
