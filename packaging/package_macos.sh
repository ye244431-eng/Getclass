#!/usr/bin/env bash
set -euo pipefail

# Build macOS .dmg installer + portable .zip (preserving .app symlinks) + core .tar.gz
# Usage: bash packaging/package_macos.sh <arch_label> <version> <core_dist_dir> <electron_out_dir> <release_dir>

ARCH_LABEL="${1:?arch_label required (amd64|arm64)}"
APP_VERSION="${2:?version required (e.g. 1.0.0)}"
CORE_DIST="${3:?core dist dir required}"
ELECTRON_OUT="${4:?electron out dir required}"
RELEASE_DIR="${5:?release output dir required}"

mkdir -p "$RELEASE_DIR"

# 1. Core CLI/Web portable tar.gz (preserves executable permissions and symlinks)
CORE_PARENT="$(dirname "$CORE_DIST")"
CORE_BASE="$(basename "$CORE_DIST")"
chmod +x "$CORE_DIST/hnfnu-monitor"
tar -C "$CORE_PARENT" -czf "$RELEASE_DIR/hnfnu-monitor-macos-${ARCH_LABEL}-dynamic.tar.gz" "$CORE_BASE"

# 2. Locate .app bundle
APP_BUNDLE="$(find "$ELECTRON_OUT" -maxdepth 2 -type d -name '*.app' | head -n 1)"
if [[ -z "$APP_BUNDLE" || ! -d "$APP_BUNDLE" ]]; then
  echo "ERROR: Could not locate .app bundle under $ELECTRON_OUT" >&2
  exit 1
fi

BACKEND_BIN="$APP_BUNDLE/Contents/Resources/backend/hnfnu-monitor/hnfnu-monitor"
if [[ -f "$BACKEND_BIN" ]]; then
  chmod +x "$BACKEND_BIN"
fi

# Ad-hoc codesign so Apple Silicon macOS can launch without 'damaged' errors
codesign --force --deep --sign - "$APP_BUNDLE"

# 3. Portable macOS .zip using ditto (preserves macOS Framework symlinks & permissions)
ditto -c -k --sequesterRsrc --keepParent "$APP_BUNDLE" \
  "$RELEASE_DIR/hnfnu-monitor-electron-macos-${ARCH_LABEL}.zip"

# 4. Native macOS .dmg installer with /Applications drag-and-drop symlink
DMG_STAGE="$(mktemp -d)"
trap 'rm -rf "$DMG_STAGE"' EXIT

ditto "$APP_BUNDLE" "$DMG_STAGE/$(basename "$APP_BUNDLE")"
ln -s /Applications "$DMG_STAGE/Applications"

cat > "$DMG_STAGE/安装说明.txt" <<'EOF'
HNFNU 选课监控工作台 (macOS)

安装方法：
1. 将 hnfnu-monitor-electron.app 拖入右侧 Applications（应用程序）文件夹即可完成安装。
2. 首次打开若 macOS 提示“无法验证开发者”或“已损坏”（因未进行 Apple 付费公证）：
   请在“终端”中执行一次以下命令后重新打开：
   xattr -cr /Applications/hnfnu-monitor-electron.app
EOF

DMG_OUT="$RELEASE_DIR/hnfnu-monitor-electron-macos-${ARCH_LABEL}-${APP_VERSION}.dmg"
rm -f "$DMG_OUT"
hdiutil create \
  -volname "HNFNU Monitor ${APP_VERSION}" \
  -srcfolder "$DMG_STAGE" \
  -ov \
  -format UDZO \
  "$DMG_OUT"

ls -lh "$RELEASE_DIR"
