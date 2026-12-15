#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TOOLCHAIN="$REPO_ROOT/.toolchain"

export JAVA_HOME="$TOOLCHAIN/jdk-17"
export ANDROID_SDK_ROOT="$TOOLCHAIN/android-sdk"
export ANDROID_HOME="$ANDROID_SDK_ROOT"
export ANDROID_USER_HOME="$TOOLCHAIN/.android"
export GRADLE_USER_HOME="$TOOLCHAIN/.gradle"
export JAVA_TOOL_OPTIONS="-Duser.home=$TOOLCHAIN/.home"
export PATH="$JAVA_HOME/bin:$ANDROID_SDK_ROOT/platform-tools:$ANDROID_SDK_ROOT/build-tools/35.0.0:$PATH"

mkdir -p "$ANDROID_USER_HOME" "$GRADLE_USER_HOME" "$TOOLCHAIN/.home"

if [ ! -x "$JAVA_HOME/bin/java" ]; then
  echo "ERROR: Missing JDK 17 at $JAVA_HOME" >&2
  exit 1
fi
if [ ! -d "$ANDROID_SDK_ROOT/platforms/android-35" ]; then
  echo "ERROR: Missing Android SDK 35 at $ANDROID_SDK_ROOT" >&2
  exit 1
fi
if [ ! -f "$SCRIPT_DIR/keystore.properties" ] || [ ! -f "$SCRIPT_DIR/gateway-release.jks" ]; then
  echo "ERROR: Missing keystore.properties or gateway-release.jks in $SCRIPT_DIR" >&2
  exit 1
fi

if [ ! -f "$SCRIPT_DIR/local.properties" ]; then
  cat > "$SCRIPT_DIR/local.properties" <<EOF
sdk.dir=$ANDROID_SDK_ROOT
EOF
fi

cd "$SCRIPT_DIR"

echo "==> Running unit tests..."
./gradlew --no-daemon :app:testDebugUnitTest

echo "==> Building signed release APK..."
./gradlew --no-daemon :app:assembleRelease

APK_PATH="$SCRIPT_DIR/app/build/outputs/apk/release/app-release.apk"
if [ ! -f "$APK_PATH" ]; then
  echo "ERROR: Expected APK not found at $APK_PATH" >&2
  exit 1
fi

echo "==> Verifying APK signature..."
"$ANDROID_SDK_ROOT/build-tools/35.0.0/apksigner" verify --print-certs --verbose "$APK_PATH"

echo ""
echo "Signed release APK ready: $APK_PATH"
