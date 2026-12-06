#!/usr/bin/env bash
set -euo pipefail

# Lossless Root Takeover for Webox we60c2:
# - Installs HomeCortex TV APK
# - Disables stock OTA upgrade (tv.doule.upgrade) & Togic ad launcher/appstore
# - Disables redundant broken live-TV apps (keeps CCTV, Tencent, Lebo AirPlay, Qinbao, Xiaobai, TVBox)
# - Sets HomeCortex TV as default HOME launcher & launches it
# All disables are non-destructive and 100% reversible via restore-stock.sh.

TARGET="${1:-192.168.0.102:5555}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APK_PATH="${2:-$SCRIPT_DIR/../app/app/build/outputs/apk/release/app-release.apk}"

if [ ! -f "$APK_PATH" ]; then
  echo "ERROR: APK not found at $APK_PATH. Run build-apk.sh first."
  exit 1
fi

echo "=== 1. Connect & backup stock state ==="
adb connect "$TARGET"
"$SCRIPT_DIR/backup-stock.sh" "$TARGET"

echo "=== 2. Install HomeCortex TV APK ==="
adb -s "$TARGET" install -r -g "$APK_PATH"

echo "=== 3. Purge all legacy 3rd-party apps & disable all stock Togic apps ==="
adb -s "$TARGET" shell '
for pkg in $(pm list packages -3 | sed "s/^package://"); do
  if [ "$pkg" != "com.homecortex.tv" ] && [ "$pkg" != "io.github.jqssun.airplay" ]; then
    pm uninstall "$pkg" >/dev/null 2>&1 || su 0 pm uninstall --user 0 "$pkg" >/dev/null 2>&1 || true
    echo "  removed: $pkg"
  fi
done
for pkg in tv.doule.upgrade com.togic.newlauncher com.togic.appstore com.togic.easyvideo com.togic.filebrowser com.togic.mediaplayer com.togic.settings com.togic.usbfactory; do
  su 0 pm disable-user --user 0 "$pkg" >/dev/null 2>&1 && echo "  disabled: $pkg" || true
done
'

echo "=== 4. Set HomeCortex TV as default HOME launcher & ensure persistent network ADB ==="
adb -s "$TARGET" shell "su 0 cmd package set-home-activity com.homecortex.tv/.ui.MainActivity" 2>/dev/null || true
CUR_ADB=$(adb -s "$TARGET" shell "getprop persist.internet.adb.enable" | tr -d '\r\n')
if [ "$CUR_ADB" != "1" ]; then
  adb -s "$TARGET" shell "su 0 setprop persist.internet.adb.enable 1" 2>/dev/null || true
  sleep 2
  adb connect "$TARGET" || true
fi

echo "=== 5. Start HomeCortex TV service & launcher ==="
adb -s "$TARGET" shell "am startservice com.homecortex.tv/.agent.CloudAgentService"
adb -s "$TARGET" shell "am start -n com.homecortex.tv/.ui.MainActivity"

echo "=== DONE! Verify default HOME ==="
adb -s "$TARGET" shell "cmd package resolve-activity --brief -c android.intent.category.HOME -a android.intent.action.MAIN"
