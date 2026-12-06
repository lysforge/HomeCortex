#!/usr/bin/env bash
set -euo pipefail

# Backup stock Webox we60c2 packages and launcher state before lossless takeover
TARGET="${1:-192.168.0.102:5555}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKUP_DIR="$SCRIPT_DIR/../backup"
mkdir -p "$BACKUP_DIR"

echo "Backing up Webox ($TARGET) state into $BACKUP_DIR ..."
adb connect "$TARGET" >/dev/null
adb -s "$TARGET" shell "pm list packages -f" > "$BACKUP_DIR/packages_all.txt"
adb -s "$TARGET" shell "pm list packages -3" > "$BACKUP_DIR/packages_3rd.txt"
adb -s "$TARGET" shell "pm list packages -d" > "$BACKUP_DIR/packages_disabled_before.txt"
adb -s "$TARGET" shell "cmd package resolve-activity --brief -c android.intent.category.HOME -a android.intent.action.MAIN" > "$BACKUP_DIR/default_home_before.txt"
adb -s "$TARGET" shell "getprop" > "$BACKUP_DIR/getprop_before.txt"

echo "Backup complete:"
ls -lh "$BACKUP_DIR"
