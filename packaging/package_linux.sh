#!/usr/bin/env bash
set -euo pipefail

# Build Linux .deb installer + portable Electron .tar.gz + core .tar.gz
# Usage: bash packaging/package_linux.sh <arch_label> <version> <core_dist_dir> <electron_out_dir> <release_dir>

ARCH_LABEL="${1:?arch_label required (amd64|arm64)}"
APP_VERSION="${2:?version required (e.g. 1.0.0)}"
CORE_DIST="${3:?core dist dir required}"
ELECTRON_OUT="${4:?electron out dir required}"
RELEASE_DIR="${5:?release output dir required}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$RELEASE_DIR"

# 1. Core CLI/Web portable tar.gz
CORE_PARENT="$(dirname "$CORE_DIST")"
CORE_BASE="$(basename "$CORE_DIST")"
chmod +x "$CORE_DIST/hnfnu-monitor"
tar -C "$CORE_PARENT" -czf "$RELEASE_DIR/hnfnu-monitor-linux-${ARCH_LABEL}-dynamic.tar.gz" "$CORE_BASE"

# 2. Locate packaged Electron directory
APP_DIR="$(find "$ELECTRON_OUT" -maxdepth 1 -mindepth 1 -type d -name 'hnfnu-monitor-electron-*' | head -n 1)"
if [[ -z "$APP_DIR" || ! -d "$APP_DIR" ]]; then
  echo "ERROR: Could not locate Electron app dir under $ELECTRON_OUT" >&2
  exit 1
fi
APP_BASE="$(basename "$APP_DIR")"

chmod +x "$APP_DIR/hnfnu-monitor-electron"
if [[ -f "$APP_DIR/resources/backend/hnfnu-monitor/hnfnu-monitor" ]]; then
  chmod +x "$APP_DIR/resources/backend/hnfnu-monitor/hnfnu-monitor"
fi

# 3. Portable Electron tar.gz (works on all Linux distributions)
tar -C "$ELECTRON_OUT" -czf "$RELEASE_DIR/hnfnu-monitor-electron-linux-${ARCH_LABEL}.tar.gz" "$APP_BASE"

# 4. Native Debian/Ubuntu .deb installer package
DEB_ROOT="$(mktemp -d)"
trap 'rm -rf "$DEB_ROOT"' EXIT

PKG_DIR="$DEB_ROOT/pkg"
mkdir -p \
  "$PKG_DIR/DEBIAN" \
  "$PKG_DIR/opt/hnfnu-monitor-electron" \
  "$PKG_DIR/usr/bin" \
  "$PKG_DIR/usr/share/applications" \
  "$PKG_DIR/usr/share/icons/hicolor/256x256/apps"

cp -a "$APP_DIR/." "$PKG_DIR/opt/hnfnu-monitor-electron/"

if [[ -f "$SCRIPT_DIR/app.png" ]]; then
  install -m 0644 "$SCRIPT_DIR/app.png" \
    "$PKG_DIR/usr/share/icons/hicolor/256x256/apps/hnfnu-monitor-electron.png"
fi

cat > "$PKG_DIR/usr/bin/hnfnu-monitor-electron" <<'EOF'
#!/usr/bin/env bash
exec /opt/hnfnu-monitor-electron/hnfnu-monitor-electron "$@"
EOF
chmod 0755 "$PKG_DIR/usr/bin/hnfnu-monitor-electron"

cat > "$PKG_DIR/usr/share/applications/hnfnu-monitor-electron.desktop" <<'EOF'
[Desktop Entry]
Name=HNFNU 选课监控工作台
GenericName=Course Monitor
Comment=HNFNU EAMS Course Monitor Desktop Workbench
Exec=/usr/bin/hnfnu-monitor-electron %U
Icon=hnfnu-monitor-electron
Terminal=false
Type=Application
Categories=Utility;Education;Network;
StartupWMClass=hnfnu-monitor-electron
EOF
chmod 0644 "$PKG_DIR/usr/share/applications/hnfnu-monitor-electron.desktop"

INSTALLED_SIZE="$(du -sk "$PKG_DIR/opt" | awk '{print $1}')"

cat > "$PKG_DIR/DEBIAN/control" <<EOF
Package: hnfnu-monitor-electron
Version: ${APP_VERSION}
Section: utils
Priority: optional
Architecture: ${ARCH_LABEL}
Installed-Size: ${INSTALLED_SIZE}
Maintainer: ye244431-eng <269612703+ye244431-eng@users.noreply.github.com>
Depends: libgtk-3-0t64 | libgtk-3-0, libnotify4, libnss3, libxss1, libxtst6, xdg-utils, libatspi2.0-0t64 | libatspi2.0-0, libuuid1, libsecret-1-0
Description: HNFNU EAMS Course Monitor Desktop Workbench (Electron)
 Local web and Electron desktop workbench for HNFNU EAMS course monitoring.
EOF
chmod 0644 "$PKG_DIR/DEBIAN/control"

cat > "$PKG_DIR/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -e
if [ -f /opt/hnfnu-monitor-electron/chrome-sandbox ]; then
  chown root:root /opt/hnfnu-monitor-electron/chrome-sandbox
  chmod 4755 /opt/hnfnu-monitor-electron/chrome-sandbox
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
EOF
chmod 0755 "$PKG_DIR/DEBIAN/postinst"

cat > "$PKG_DIR/DEBIAN/postrm" <<'EOF'
#!/usr/bin/env bash
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
EOF
chmod 0755 "$PKG_DIR/DEBIAN/postrm"

DEB_OUT="$RELEASE_DIR/hnfnu-monitor-electron-linux-${ARCH_LABEL}-${APP_VERSION}.deb"
rm -f "$DEB_OUT"
dpkg-deb --build --root-owner-group "$PKG_DIR" "$DEB_OUT"

ls -lh "$RELEASE_DIR"
