#!/usr/bin/env bash
set -euo pipefail

# One-click rollback to restore stock Webox we60c2 launcher and all disabled apps
TARGET="${1:-192.168.0.102:5555}"

adb connect "$TARGET"

RESTORE_PKGS=(
  "com.togic.newlauncher"
  "com.togic.appstore"
  "com.togic.easyvideo"
  "com.togic.livevideo"
  "tv.doule.upgrade"
  "com.dianshijia5.live"
  "com.ipv6tv.live"
  "com.tvbox.yijia"
  "com.wmdz.tvboxtv"
  "com.xftv.tv"
  "mtv.ys238.tvsd"
  "com.github.tvbox.osc.tk"
  "com.lucky.tv"
  "com.palayer.ku9"
  "com.doudousj77.tvapp"
  "com.TomatoFTY0606.android.ty"
  "com.amtv.amtv"
  "com.huawei.himovceif"
  "com.xx.zb"
  "com.shafa.market"
  "com.qy.kktv"
  "com.elinkway.tvlive2"
)

for pkg in "${RESTORE_PKGS[@]}"; do
  adb -s "$TARGET" shell "su 0 pm enable $pkg" >/dev/null 2>&1 && echo "  enabled: $pkg" || true
done

adb -s "$TARGET" shell "su 0 cmd package set-home-activity com.togic.newlauncher/.HomeNavigationActivity" 2>/dev/null || true
adb -s "$TARGET" shell "am start -n com.togic.newlauncher/.HomeNavigationActivity" || true
echo "Restored stock Webox launcher."
