#!/bin/bash
# Run with a booted portrait iPhone simulator and XcodeGen.
set -euo pipefail
export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
root="$(cd "$(dirname "$0")/.." && pwd)"
device="${SIMULATOR_UDID:-$(xcrun simctl list devices booted -j | python3 -c '
import json,sys
print(next((d["udid"] for group in json.load(sys.stdin)["devices"].values()
            for d in group if "iPhone" in d["deviceTypeIdentifier"]), ""))')}"
[[ -n "$device" ]] || { echo "Boot an iPhone simulator first."; exit 1; }
work="$(mktemp -d)"
bundle="dev.stellar.menucheck.t$(openssl rand -hex 6)"
cleanup() {
    xcrun simctl uninstall "$device" "$bundle" >/dev/null 2>&1 || true
    xcrun simctl uninstall "$device" "$bundle.tests.xctrunner" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT
cd "$work"
mkdir MenuTests
cp "$root/tests/PhoneMenuChecks.swift" MenuTests/
cp -R "$root/ios/TerminalPhone" .
cp "$root/ios/Discovery.plist" .
sed "s/dev.stellar.smartterminal.phone/$bundle/g" "$root/ios/project.yml" > project.yml
cat >> project.yml <<YML
  MenuTests:
    type: bundle.ui-testing
    platform: iOS
    sources: [MenuTests]
    dependencies:
      - target: TerminalPhone
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: $bundle.tests
        GENERATE_INFOPLIST_FILE: YES
        TEST_TARGET_NAME: TerminalPhone
schemes:
  MenuCheck:
    build:
      targets:
        TerminalPhone: all
        MenuTests: [test]
    test:
      targets: [MenuTests]
YML
sed -i '' 's/link.startOnce()/link.simulateMenuFeed()/' TerminalPhone/TerminalPhone.swift
cat >> TerminalPhone/Link.swift <<'SWIFT'

extension Link {
    func simulateMenuFeed() {
        connected = true
        canReadHistory = true
        remoteControl = true
        canLocate = true
        target = "piano"
        screen = "Playing"
        Task {
            try? await Task.sleep(for: .seconds(9))
            for i in 0..<40 {
                try? await Task.sleep(for: .milliseconds(1050))
                screen = "Track " + String(i)
                latency = i % 2 == 0 ? 40 : 124
            }
        }
    }
}
SWIFT
xcodegen generate
xcodebuild -scheme MenuCheck -destination "platform=iOS Simulator,id=$device" -derivedDataPath build -parallel-testing-enabled NO test
