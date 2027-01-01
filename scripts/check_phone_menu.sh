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
sed -i '' -e 's/link.startOnce()/link.simulateMenuFeed()/' \
    -e 's/recovering = request }/recovering = request; link.simulateEdit() }/' \
    -e 's/SettingsButton {$/SettingsButton { link.scheduleMenuChange()/' \
    -e 's/^[ ]*settingsMenu(previous, label: previousLabel)$/            settingsMenu(previous, label: previousLabel).accessibilityValue("font-\\(Int(textSize))")/'  TerminalPhone/TerminalPhone.swift
# Keep a keyboard inset alive after the terminal has lost focus, as during
# a system overlay. Only edit the isolated simulator build.
sed -i '' 's/textViewDidBeginEditing(_ textView: UITextView) { focusChanged(true) }/textViewDidBeginEditing(_ textView: UITextView) { focusChanged(true); interruptOnce() }/' TerminalPhone/TerminalSurface.swift
cat >> TerminalPhone/TerminalSurface.swift <<'SWIFT'

extension TerminalKeyboard {
    private static var interrupted = false
    func interruptOnce() {
        guard ProcessInfo.processInfo.arguments.contains("-InterruptKeyboard"), !Self.interrupted else { return }
        Self.interrupted = true
        Task { [weak self] in
            try? await Task.sleep(for: .seconds(1.5))
            guard let self, let window = self.window, self.isFirstResponder else { return }
            let field = UITextField(frame: CGRect(x: 0, y: 0, width: 1, height: 1))
            field.inputView = UIView(frame: CGRect(x: 0, y: 0, width: window.bounds.width, height: 270))
            window.addSubview(field)
            field.becomeFirstResponder()
            try? await Task.sleep(for: .seconds(5))
            field.resignFirstResponder()
            field.removeFromSuperview()
        }
    }
}
SWIFT
# XCTest blocks during press(). Mark only a rendered, then dismissed preview.
sed -i '' '/Text("松开返回")/a\
                            .onDisappear { if card.text == "Rehearsal complete" && link.peek == nil { link.panes[1].state = "done" } }
' TerminalPhone/TerminalPhone.swift
# Expose the actual scroll offset only in this isolated UI test build.
sed -i '' '/edge.isHidden =/a\
        accessibilityValue = bounds.minX > 8 ? "panned" : "leading"
' TerminalPhone/TerminalLayout.swift
# XCTest clips tall text views to the screen. Report the actual content origin.
sed -i '' '/var top: CGFloat = 0/a\
        var peakY: CGFloat = -100000
' TerminalPhone/TerminalReader.swift
sed -i '' '/viewport.top = frame.minY/a\
        if ProcessInfo.processInfo.arguments.contains("-EdgeReader") { viewport.peakY = max(viewport.peakY, frame.minY); regions.surface?.output.accessibilityIdentifier = "peakY_\\(Int(viewport.peakY))" }\
        if ProcessInfo.processInfo.arguments.contains("-ScrollReader") { regions.surface?.output.accessibilityIdentifier = "readerY_\\(Int(frame.minY))" }
' TerminalPhone/TerminalReader.swift
# Model a narrow multitasking window and acknowledge pane picks in the socketless iPad fixture.
sed -i '' 's/WindowGroup { Console() }/WindowGroup { Console().frame(width: ProcessInfo.processInfo.arguments.contains("-NarrowPad") ? 600 : nil) }/' TerminalPhone/TerminalPhone.swift
sed -i '' '/func choose(_ pane: Pane, locateOnDesktop: Bool = false) {/a\
        if ProcessInfo.processInfo.arguments.contains("-PadSidebar") { target = pane.id; return }
' TerminalPhone/Link.swift
# Stand in for a full-screen application with no local scroll range.
sed -i '' '/func dragWheel(up: Bool) {/a\
        if ProcessInfo.processInfo.arguments.contains("-ShortReader") { remoteScrolling = true; screen = up ? "Earlier orchard" : "Latest orchard"; return }
' TerminalPhone/Link.swift
# Record accepted keys without a connection, only in the gesture fixture.
sed -i '' '/^        keystrokes.append(value)/i\
        if ProcessInfo.processInfo.arguments.contains("-CursorKeys"), let key = value["key"] { delivery += String(key.prefix(1)); return }
' TerminalPhone/Link.swift
cat >> TerminalPhone/Link.swift <<'SWIFT'

extension Link {
    func simulateEdit() {
        guard ProcessInfo.processInfo.arguments.contains("-EditDuringRecovery") else { return }
        Task {
            try? await Task.sleep(for: .milliseconds(200))
            draft = "Updated score"
        }
    }

    func scheduleMenuChange() {
        let args = ProcessInfo.processInfo.arguments
        guard args.contains("-MenuReplace") || args.contains("-MenuRevoke") else { return }
        Task {
            try? await Task.sleep(for: .seconds(1))
            if args.contains("-MenuReplace") {
                panes[0] = Pane(session: "new-music", id: target, name: "Piano")
            } else {
                canReadHistory = false
            }
        }
    }

    func simulateMenuFeed() {
        if ProcessInfo.processInfo.arguments.contains("-Gallery"), !photoHistory.isEmpty { return }
        connected = true
        canReadHistory = true
        remoteControl = true
        canLocate = true
        target = "piano"
        if ProcessInfo.processInfo.arguments.contains("-Presets") {
            draftKey = DraftKey(computer: "studio", pane: "music", persistent: false)
            draft = "Original note"
            presetAccess = true
            if ProcessInfo.processInfo.arguments.contains("-Conversation") { inputProgram = .codex }
        }
        if ProcessInfo.processInfo.arguments.contains("-LocalCommands") {
            draftKey = DraftKey(computer: "studio", pane: "music", persistent: true)
            try! DraftStore.saveCommands([SavedCommand(title: "Practice", text: "echo chime")], for: "studio")
        }
        if ProcessInfo.processInfo.arguments.contains("-Recovery") {
            draftKey = DraftKey(computer: "music", pane: "piano", persistent: false)
            draft = "First score"
            unconfirmed = Submission(target: target, key: draftKey, execute: false, content: "Previous score")
        }
        history = History(rows: ["print track", "song"], commands: [0], before: "")
        let churn = ProcessInfo.processInfo.arguments.contains("-MenuChurn")
        let transitions = ProcessInfo.processInfo.arguments.contains("-MenuTransitions")
        if churn || transitions {
            inputAction = InputAction(take: false, revision: "start", target: target)
            draft = "Saved note"
        }
        screen = "Playing"
        panes = [Pane(session: "music", id: target, name: "Piano")]
        panes.append(Pane(session: "strings", id: "violin", name: "Violin"))
        if ProcessInfo.processInfo.arguments.contains("-Gallery") {
            let key = DraftKey(computer: "studio", pane: "music", persistent: false)
            draftKey = key
            inputState = .mine
            inputAction = InputAction(take: false, revision: "sheet", target: target)
            screen = "[Image #1] [Image #2]  "
            cursor = screen?.utf16.count
            colors = [[0, 0x343147]]
            if ProcessInfo.processInfo.arguments.contains("-Inline") {
                screen = "Studio\n\n\n\n\n› [Image #1] [Image #2]  "
                colors = (1...5).map { [$0, 0x343147] }
                cursor = screen?.utf16.count
            }
            var palette = [UIColor.systemBlue, UIColor.systemOrange]
            if ProcessInfo.processInfo.arguments.contains("-PendingFrame") {
                screen = "Studio\n\n\n\n\n\n\n› [Image #1] [Image #2] "
                colors = (3...7).map { [$0, 0x343147] }
                cursor = screen?.utf16.count
                palette.append(.systemGreen)
            }
            for color in palette {
                let size = palette.count == 3 ? CGSize(width: 130, height: 280) : CGSize(width: 260, height: 160)
                let sheet = UIGraphicsImageRenderer(size: size).image { ctx in
                    color.setFill()
                    ctx.fill(CGRect(origin: .zero, size: size))
                    UIColor.white.setFill()
                    ctx.cgContext.fillEllipse(in: CGRect(x: size.width / 2 - 40, y: size.height / 2 - 40, width: 80, height: 80))
                }
                rememberPhoto(sheet.jpegData(compressionQuality: 0.9)!, id: UUID(), key: key)
            }
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-PickerEdit") {
            let studio = Invite(v: 1, host: "studio.example.invalid", port: 8700, pin: "studio", secret: "", name: "Studio")
            current = studio
            computers = [studio]
        }
        if ProcessInfo.processInfo.arguments.contains("-ProjectPicker") {
            readOnly = false
            let venue = Invite(v: 1, host: "venue.example.invalid", port: 8700, pin: "venue", secret: "", name: "Venue")
            current = venue
            computers = [venue]
            projects = [Project(id: "studio", name: "/Samples/Studio")]
            if ProcessInfo.processInfo.arguments.contains("-CodexProfiles") {
                updateCodexProfiles([["id":"studio-a", "port":"8123", "full":false],
                                     ["id":"studio-b", "port":"8123", "full":true]])
                recordCodexLaunch(["accepted":true, "created":"hall", "codexProfile":""])
                precondition(lastCodexProfile == nil)
                if ProcessInfo.processInfo.arguments.contains("-LastCodex") {
                    recordCodexLaunch(["accepted":true, "created":"hall", "codexProfile":"studio-b"])
                    recordCodexLaunch(["accepted":false, "created":"hall", "codexProfile":"studio-a"])
                    precondition(lastCodexProfile?.id == "studio-b")
                }
            }
            if ProcessInfo.processInfo.arguments.contains("-OpenWindows") {
                updateWindows([["id":"east","name":"Concert","project":"studio"],
                               ["id":"west","name":"Concert","project":""]])
            }
            if ProcessInfo.processInfo.arguments.contains("-BackgroundGrant") {
                let rights = ProcessInfo.processInfo.arguments.contains("-PreviewOnly") ? "preview" : "attach,end,extend,preview"
                if rights == "preview" {
                    remoteControl = false
                    projects = []
                    readOnly = true
                }
                updateBackground([["id": "timed-mix", "rights": rights, "name": "Studio Mix", "preview": "1", "memory": "64", "cpu": "2"]])
            }
        }
        if ProcessInfo.processInfo.arguments.contains("-WindowLayout") {
            func instrument(_ id: String, _ room: String) -> Pane {
                Pane(session: id, unread: id == "bass", id: id,
                     name: room + " · Atlas (with proxy 8123 & full access) · 1",
                     window: room, windowID: room, project: room, projectID: "studio")
            }
            panes = [instrument("piano", "Garden"), instrument("bass", "Orchard"),
                     instrument("reed", "Concert"), instrument("horn", "Concert")]
            if ProcessInfo.processInfo.arguments.contains("-WindowCard") {
                func shell(_ id: String) -> Pane {
                    Pane(session: id, unread: id == "drum", id: id, name: "Concert · Concert · Shell · 1",
                         window: "Concert", windowID: "Concert", project: "Concert", projectID: "studio")
                }
                panes = [instrument("reed", "Concert"), shell("piano"), shell("drum"),
                         instrument("bass", "Orchard"), instrument("wind", "Garden")]
            }
            updateWindows(["Garden", "Orchard", "Concert"].map { ["id": $0, "name": $0, "project": "studio"] })
        }
        if ProcessInfo.processInfo.arguments.contains("-PickerLayout") {
            let project = "forest_observatory"
            let tab = "Atlas (with proxy 8123 & full access)-" + project
            let track = Pane(session: "trees", unread: true, id: "trees",
                             name: "Field · " + String(tab.prefix(48)) + " · 1",
                             window: "Field", windowID: "field", project: project, projectID: "forest")
            panes.append(track)
            recentSessions = [track.session]
        }
        if ProcessInfo.processInfo.arguments.contains("-LongPaneNames") {
            let window = "Orchestra (evening recording session)-Winter Suite"
            func track(_ id: String, _ tab: String, _ unread: Bool = false) -> Pane {
                Pane(session: id, unread: unread, id: id, name: window + " · " + String(tab.prefix(48)) + " · 1",
                     window: window, windowID: "concert", project: "Winter Suite", projectID: "suite")
            }
            panes += [track("mix", window), track("drums", "Percussion", true),
                      track("audio", "Live recording and acoustic calibration for the rehearsal")]
        }
        if ProcessInfo.processInfo.arguments.contains("-ChatDefaults") {
            draftKey = DraftKey(computer: "studio", pane: "music", persistent: false)
            let prompt = "› Ask Codex to do anything\n  GPT-5 · Studio\n  ? for shortcuts"
            screen = prompt
            cursor = 2
            inputProgram = InputProgram.detect(nil, screen: prompt, cursor: cursor) ?? .shell
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-PhotoStudio") {
            draftKey = DraftKey(computer: "studio", pane: "music", persistent: false)
            acceptsPhotos = true
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-CursorKeys") {
            draftKey = DraftKey(computer: "studio", pane: "music", persistent: false)
            screen = "› abcdefghij"
            cursor = screen?.utf16.count
            delivery = "Keys "
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-Peek") {
            visitedScreens["strings"] = "Rehearsal complete"
            recentSessions = ["music", "strings"]
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-PaneSignals") {
            panes[1].state = "output"
            panes[1].unread = true
            panes.append(Pane(session: "winds", state: "done", unread: true, id: "flute", name: "Flute"))
            panes.append(Pane(session: "brass", state: "failed", id: "horn", name: "Horn"))
            panes.append(Pane(session: "mallets", state: "waiting", id: "bells", name: "Bells"))
            panes.append(Pane(session: "percussion", state: "waiting", id: "drums", name: "Drums"))
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-TakeInput") {
            readOnly = false
            inputState = .released
            inputBusy = true
            inputAction = InputAction(take: true, revision: "score", target: target)
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-ShortReader") {
            history = nil
            readOnly = false
            screenScope = (target, "music", "orchard")
            wheelEnabled = true
            screen = "Latest orchard"
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-EdgeReader") {
            screen = (0..<48).map { "Orchard row \($0)" }.joined(separator: "\n")
            cursor = screen?.utf16.count
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-ScrollReader") {
            screen = (0..<240).map { "Orchard catalogue · 第 \($0) 行 🌲" }.joined(separator: "\n")
            cursor = screen?.utf16.count
            return
        }
        if ProcessInfo.processInfo.arguments.contains("-WideReader") {
            let rule = String(repeating: "────────────────────────  ", count: 2) + "────────────────────────"
            screen = ["Music library", "", "Title                     Composer                  Instrument",
                      rule, "Wild roses                Lily                      Piano", "", "~~~",
                      "let catalogue = library.pieces.filter { $0.available }.map { $0.instrument }", "~~~"].joined(separator: "\n")
            return
        }
        func event(_ i: Int) -> PhoneEvent {
            PhoneEvent(["id": String(i), "target": target, "kind": i == 0 ? "idle" : i >= 24 ? "alert" : "waiting",
                        "time": String(100000 + i)])!
        }
        events = (0..<24).map(event)
        Task {
            try? await Task.sleep(for: .seconds(6))
            for i in 0..<2400 {
                try? await Task.sleep(for: .milliseconds(80))
                screen = "Track " + String(i)
                if i % 10 == 0 {
                    latency = i % 20 == 0 ? 40 : 424
                    desktopPath = i % 20 == 0 ? "direct" : "peer-relay"
                    if churn {
                        inputAction = InputAction(take: false, revision: String(i), target: target)
                        draft = "Saved note " + String(i)
                    }
                    if transitions {
                        let enabled = i % 20 != 0
                        canReadHistory = enabled
                        canLocate = enabled
                        inputAction = enabled ? InputAction(take: false, revision: String(i), target: target) : nil
                        draft = enabled ? "Recorder" : ""
                    }
                    let item = event(i + 24)
                    events.append(item)
                    notice = item
                }
            }
        }
    }
}
SWIFT
# Exercise the real camera controls and editor without simulator camera hardware.
python3 - <<'PY'
from pathlib import Path
p = Path("TerminalPhone/BatchCamera.swift")
s = p.read_text().replace("    func start() async {", """    func start() async {
        if ProcessInfo.processInfo.arguments.contains("-PhotoStudio") { ready = true; return }
""").replace("    func capture(_ append: @escaping (Data) -> Void) {", """    func capture(_ append: @escaping (Data) -> Void) {
        if ProcessInfo.processInfo.arguments.contains("-PhotoStudio") {
            let sheet = UIGraphicsImageRenderer(size: CGSize(width: 260, height: 180)).image { ctx in
                UIColor.white.setFill()
                ctx.fill(CGRect(x: 0, y: 0, width: 260, height: 180))
            }
            append(sheet.jpegData(compressionQuality: 0.92)!)
            return
        }
""")
p.write_text(s)
p = Path("TerminalPhone/Link.swift")
s = p.read_text().replace("        guard acceptsSelection(origin) else { return }", """        guard acceptsSelection(origin) else { return }
        if ProcessInfo.processInfo.arguments.contains("-PhotoStudio") {
            if ProcessInfo.processInfo.arguments.contains("-RejectFirst"), error.isEmpty {
                sending = true
                Task { @MainActor in
                    try? await Task.sleep(for: .milliseconds(400))
                    self.error = "输入状态已变化，未发送，请核对终端"
                    self.sending = false
                }
                return
            }
            error = ""
            delivery = "Received " + String(images.count)
            queued?()
            return
        }""")
# Exercise the real catalog decoder without connecting to a desktop.
s = s.replace("    func fetchPresets() {", r"""    func fetchPresets() {
        if ProcessInfo.processInfo.arguments.contains("-Presets") {
            presetRequest = ("fixture", menuContext)
            receivePresets(["project": "Concert", "blocker": "", "items": [
                ["id": "one", "scope": "project", "title": "Warmup", "text": "echo tune\necho play"],
                ["id": "two", "scope": "global", "title": "Tempo", "text": "echo tempo"]
            ]], ticket: "fixture")
            return
        }
""")
# Mirror warm suspension in this socketless test app.
s = s.replace("    func background() {", """    func background() {
        if ProcessInfo.processInfo.arguments.contains("-PhotoStudio") {
            menuEpoch &+= 1
            objectWillChange.send()
            return
        }
""")
p.write_text(s)
PY
xcodegen generate
xcodebuild -scheme MenuCheck -destination "platform=iOS Simulator,id=$device" -derivedDataPath build -parallel-testing-enabled NO "$@" test
