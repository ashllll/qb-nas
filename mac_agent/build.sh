#!/bin/bash
# 构建 QBNAS 剪贴板代理.app（SwiftPM Universal Binary：arm64 + x86_64，内嵌 SMAppService LaunchAgent plist）
set -euo pipefail
cd "$(dirname "$0")"

APP_NAME="NAS 剪贴板代理"
BUILD_DIR="build"
APP="$BUILD_DIR/$APP_NAME.app"
SIGN_IDENTITY="${CODESIGN_IDENTITY:--}"

rm -rf "$APP"
mkdir -p \
  "$APP/Contents/MacOS" \
  "$APP/Contents/Resources" \
  "$APP/Contents/Library/LaunchAgents"

echo "== 编译 Universal Binary (arm64 + x86_64)"
swift build -c release --arch arm64 --arch x86_64

UNIVERSAL_BIN=".build/apple/Products/Release/QBNASAgent"
if [ ! -f "$UNIVERSAL_BIN" ]; then
  echo "ERROR: 未找到通用二进制产物 $UNIVERSAL_BIN" >&2
  exit 1
fi
cp "$UNIVERSAL_BIN" "$APP/Contents/MacOS/QBNASAgent"
chmod 755 "$APP/Contents/MacOS/QBNASAgent"

cp Resources/Info.plist "$APP/Contents/Info.plist"
cp Resources/com.qbnas.macagent.plist "$APP/Contents/Library/LaunchAgents/com.qbnas.macagent.plist"
cp Resources/AppIcon.icns "$APP/Contents/Resources/AppIcon.icns" 2>/dev/null || true

echo "== 签名（${SIGN_IDENTITY}）"
if [ "$SIGN_IDENTITY" = "-" ]; then
  codesign --force --deep --sign - --timestamp=none "$APP" >/dev/null 2>&1 || codesign --force --deep --sign - "$APP"
else
  codesign --force --deep --options runtime --sign "$SIGN_IDENTITY" "$APP"
fi

echo "== 校验"
plutil -lint "$APP/Contents/Info.plist"
plutil -lint "$APP/Contents/Library/LaunchAgents/com.qbnas.macagent.plist"
lipo -info "$APP/Contents/MacOS/QBNASAgent"
codesign --verify --deep --strict --verbose=2 "$APP" 2>&1 | tail -3
/usr/bin/plutil -extract LSUIElement raw "$APP/Contents/Info.plist"
echo "== 产物：$PWD/$APP"
