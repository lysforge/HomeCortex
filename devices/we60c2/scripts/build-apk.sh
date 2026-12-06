#!/usr/bin/env bash
set -euo pipefail

# Build HomeCortex TV APK using local JDK 17 + Android SDK 34 + Gradle 8.7
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/../app" && pwd)"

JDK_HOME="${JAVA_HOME:-}"
if [ -z "$JDK_HOME" ] || [ ! -x "$JDK_HOME/bin/java" ]; then
  JDK_HOME="$(find "$HOME/.jdks" "$HOME/.sdkman/candidates/java" -maxdepth 4 -name "Home" -type d 2>/dev/null | grep -i "17" | head -n 1 || true)"
fi
if [ -z "$JDK_HOME" ] || [ ! -x "$JDK_HOME/bin/java" ]; then
  JDK_HOME="$(dirname "$(dirname "$(readlink -f "$(command -v java)" 2>/dev/null || command -v java)")" 2>/dev/null || true)"
fi
ANDROID_SDK="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
GRADLE_BIN="${GRADLE_BIN:-$HOME/.gradle-dist/gradle-8.7/bin/gradle}"

if [ -z "$JDK_HOME" ] || [ ! -x "$JDK_HOME/bin/java" ]; then
  echo "ERROR: JDK 17 not found. Set JAVA_HOME or install into ~/.jdks"
  exit 1
fi
if [ ! -d "$ANDROID_SDK/platforms/android-34" ]; then
  echo "ERROR: Android SDK 34 not found at $ANDROID_SDK"
  exit 1
fi
if [ ! -x "$GRADLE_BIN" ]; then
  GRADLE_BIN="$(command -v gradle || true)"
fi
if [ -z "$GRADLE_BIN" ]; then
  echo "ERROR: gradle not found"
  exit 1
fi

export JAVA_HOME="$JDK_HOME"
export ANDROID_HOME="$ANDROID_SDK"
export ANDROID_SDK_ROOT="$ANDROID_SDK"

echo "sdk.dir=$ANDROID_SDK" > "$APP_DIR/local.properties"

cd "$APP_DIR"
"$GRADLE_BIN" --no-daemon assembleRelease

APK_PATH="$APP_DIR/app/build/outputs/apk/release/app-release.apk"
echo "Built APK: $APK_PATH"
ls -lh "$APK_PATH"
