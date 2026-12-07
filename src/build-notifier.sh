#!/bin/bash
# build-notifier.sh LOGO.png OUT_DIR
# Builds "OUT_DIR/Log Sorter.app": a background AppleScript app with the
# logo as its icon, used to show the watcher's notifications.
set -e
LOGO="$1"; OUT="$2"
HERE="$(cd "$(dirname "$0")" && pwd)"
APPB="$OUT/Log Sorter.app"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# Icon: every size macOS asks for, from the 1024 px logo.
ICONSET="$TMP/logo.iconset"
mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s "$LOGO" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  d=$((s * 2))
  sips -z $d $d "$LOGO" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$TMP/applet.icns"

rm -rf "$APPB"
osacompile -o "$APPB" "$HERE/notifier.applescript"
cp "$TMP/applet.icns" "$APPB/Contents/Resources/applet.icns"
rm -f "$APPB/Contents/Resources/Assets.car"   # else its built-in icon wins
P="$APPB/Contents/Info.plist"
plutil -replace CFBundleIdentifier -string "com.user.logbucketsorter.notifier" "$P"
plutil -replace CFBundleName -string "Log Sorter" "$P"
plutil -replace LSUIElement -bool true "$P"     # no Dock icon while it runs
plutil -remove CFBundleIconName "$P" 2>/dev/null || true
# Changing the bundle breaks osacompile's signature: sign it again (ad hoc).
codesign --force --deep -s - "$APPB" >/dev/null 2>&1
touch "$APPB"
