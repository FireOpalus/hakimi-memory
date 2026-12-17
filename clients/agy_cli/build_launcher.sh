#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_NAME="HakimiMemoryAGY"
BUNDLE_ID="com.boiser.hakimi-memory-agy"
DEST_DIR="${HOME}/Applications"
DEST_APP="${DEST_DIR}/${APP_NAME}.app"
STAGE_APP="${DEST_DIR}/.${APP_NAME}.app.stage.$$"
OLD_APP="${DEST_DIR}/.${APP_NAME}.app.old.$$"

cleanup() {
    rm -rf "${STAGE_APP}"
}
trap cleanup EXIT

mkdir -p "${DEST_DIR}"
rm -rf "${STAGE_APP}" "${OLD_APP}"
mkdir -p "${STAGE_APP}/Contents/MacOS"

xcrun clang -O2 -Wall -Wextra -Werror \
    -target arm64-apple-macosx13.0 \
    "${SCRIPT_DIR}/launcher.c" \
    -o "${STAGE_APP}/Contents/MacOS/${APP_NAME}"
chmod 0755 "${STAGE_APP}/Contents/MacOS/${APP_NAME}"

cat > "${STAGE_APP}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleDevelopmentRegion</key>
	<string>en</string>
	<key>CFBundleDisplayName</key>
	<string>${APP_NAME}</string>
	<key>CFBundleExecutable</key>
	<string>${APP_NAME}</string>
	<key>CFBundleIdentifier</key>
	<string>${BUNDLE_ID}</string>
	<key>CFBundleInfoDictionaryVersion</key>
	<string>6.0</string>
	<key>CFBundleName</key>
	<string>${APP_NAME}</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleShortVersionString</key>
	<string>1.0.0</string>
	<key>CFBundleVersion</key>
	<string>1</string>
	<key>LSMinimumSystemVersion</key>
	<string>13.0</string>
	<key>LSUIElement</key>
	<true/>
</dict>
</plist>
EOF
printf 'APPL????' > "${STAGE_APP}/Contents/PkgInfo"
plutil -lint "${STAGE_APP}/Contents/Info.plist" >/dev/null

SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | grep -E 'Developer ID Application:|Apple Development:' | head -n 1 | sed -E 's/.*"([^"]+)".*/\1/' || true)"
if [ -n "${SIGN_ID}" ]; then
    codesign --force --options runtime --sign "${SIGN_ID}" --identifier "${BUNDLE_ID}" "${STAGE_APP}"
else
    codesign --force --sign - --identifier "${BUNDLE_ID}" "${STAGE_APP}"
fi
codesign --verify --deep --strict "${STAGE_APP}"

if [ -e "${DEST_APP}" ]; then
    mv "${DEST_APP}" "${OLD_APP}"
fi
if mv "${STAGE_APP}" "${DEST_APP}"; then
    rm -rf "${OLD_APP}"
else
    if [ -e "${OLD_APP}" ]; then
        mv "${OLD_APP}" "${DEST_APP}" || true
    fi
    exit 1
fi

touch "${DEST_APP}"
LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
if [ -x "${LSREG}" ]; then
    "${LSREG}" -f "${DEST_APP}" >/dev/null 2>&1 || true
fi

echo "Installed ${DEST_APP}/Contents/MacOS/${APP_NAME}"
