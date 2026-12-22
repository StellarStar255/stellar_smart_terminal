// Injected only into the simulator harness. Exercise the real sheet and polling task.
extension Console {
    func checkOverview() async {
        let result = URL.documentsDirectory.appending(path: "result")
        guard !FileManager.default.fileExists(atPath: result.path) else { return }
        func stage(_ name: String) {
            try! name.write(to: result, atomically: true, encoding: .utf8)
        }
        func wait(_ limit: Int = 160, until ready: () -> Bool) async -> Bool {
            for _ in 0..<limit {
                if ready() { return true }
                try? await Task.sleep(for: .milliseconds(50))
            }
            return false
        }
        stage("starting overview")
        try? await Task.sleep(for: .seconds(1))
        stage("first peer")
        link.connect(#"TEST_INVITATION"#)
        guard await wait(until: { link.control && link.computers.count == 1 }) else { return }
        let origin = link.activePin!
        try? await Task.sleep(for: .milliseconds(600))
        choosingPane = false
        link.disconnect()
        stage("second peer")
        link.connect(#"OTHER_INVITATION"#)
        guard await wait(until: { link.control && link.computers.count == 2 }) else { return }
        let current = link.activePin!
        try? await Task.sleep(for: .milliseconds(600))
        choosingPane = false
        try? await Task.sleep(for: .milliseconds(700))
        let old = link.summaryDates[origin]
        stage("open picker")
        choosingComputer = true
        guard await wait(until: { link.summaryDates[origin] != old && link.summaryDates[origin] != nil }) else { return }
        for cycle in 1...2 {
            stage("poll \(cycle)")
            let last = link.summaryDates[origin]
            guard await wait(800, until: { link.summaryDates[origin] != last }),
                  link.summaryDates[origin] != nil, link.activePin == current, choosingComputer else { return }
        }
        stage("open attention")
        openAttention(origin)
        guard await wait(until: { link.activePin == origin && link.control && showingAttention }),
              !choosingPane && !choosingComputer else { return }
        guard await wait(until: { link.summaryDates[current] != nil }) else { return }
        // A true binding precedes UIKit presentation. Wait until the sheet can
        // actually be interacted with before requesting the next computer.
        let scene = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first!
        stage("background preview with sheet")
        guard let window = scene.keyWindow, preview == .normal else { return }
        for mode in [BackgroundPreview.normal, .blurred, .hidden, .normal] {
            preview = mode
            try? await Task.sleep(for: .milliseconds(150))
            for _ in 0..<2 {
                NotificationCenter.default.post(name: UIScene.willDeactivateNotification, object: scene)
            }
            let shields = window.subviews.compactMap { $0 as? PreviewShield }
            if mode == .normal {
                precondition(shields.isEmpty)
            } else {
                precondition(shields.count == 1 && window.subviews.last === shields.first)
                let shield = shields[0]
                precondition(shield.frame == window.bounds && !shield.isUserInteractionEnabled)
                precondition((shield.effect is UIBlurEffect) == (mode == .blurred))
                precondition((shield.backgroundColor == .black) == (mode == .hidden))
            }
            NotificationCenter.default.post(name: UIScene.didActivateNotification, object: scene)
            precondition(!window.subviews.contains { $0 is PreviewShield })
        }
        func presented() -> Bool {
            guard let sheet = scene.keyWindow?.rootViewController?.presentedViewController else { return false }
            return sheet.viewIfLoaded?.window != nil && !sheet.isBeingPresented && !sheet.isBeingDismissed
        }
        stage("first attention presentation")
        guard await wait(until: presented) else { return }
        stage("attention switch")
        attentionPin = current
        showingAttention = false
        guard await wait(until: { link.activePin == current && link.control && showingAttention }) else { return }
        stage("second attention presentation")
        guard await wait(until: presented) else { return }
        showingAttention = false
        try? await Task.sleep(for: .milliseconds(700))
        stage("immersive reader")
        immersive = true
        snapshot = link.screen ?? ""
        linesVisible = true
        try? await Task.sleep(for: .milliseconds(800))
        guard immersive && linesVisible && !snapshot.isEmpty else { return }
        linesVisible = false
        guard await wait(until: { snapshot.isEmpty }) else { return }
        immersive = false
        stage("full editor")
        link.draft = "Maple"
        fullEditor = link.composerDestination
        func editor(in root: UIView) -> UITextView? {
            if let text = root as? UITextView, text.isEditable, text.text == "Maple" { return text }
            for child in root.subviews {
                if let result = editor(in: child) { return result }
            }
            return nil
        }
        guard await wait(until: { scene.windows.contains { editor(in: $0) != nil } }),
              let view = scene.windows.compactMap({ editor(in: $0) }).first else { return }
        try? await Task.sleep(for: .milliseconds(500))
        stage("full editor preview")
        preview = .hidden
        try? await Task.sleep(for: .milliseconds(150))
        NotificationCenter.default.post(name: UIScene.willDeactivateNotification, object: scene)
        precondition(view.window?.subviews.last is PreviewShield)
        NotificationCenter.default.post(name: UIScene.didActivateNotification, object: scene)
        precondition(!window.subviews.contains { $0 is PreviewShield })
        preview = .normal
        view.selectedRange = NSRange(location: 5, length: 0)
        view.insertText(" Leaf")
        guard await wait(until: { link.draft == "Maple Leaf" }) else { return }
        stage("undo")
        view.undoManager?.undo()
        guard await wait(until: { link.draft == "Maple" }) else { return }
        stage("redo")
        view.undoManager?.redo()
        guard await wait(until: { link.draft == "Maple Leaf" }) else { return }
        stage("Chinese composition")
        let prefix = "Maple Leaf"
        view.selectedRange = NSRange(location: prefix.utf16.count, length: 0)
        for spelling in ["p", "pi", "pin", "pi", "p", "pin"] {
            view.setMarkedText(spelling, selectedRange: NSRange(location: spelling.utf16.count, length: 0))
            try? await Task.sleep(for: .milliseconds(90))
            guard view.markedTextRange != nil, view.text == prefix + spelling,
                  link.draft == view.text else { return }
        }
        stage("cancel marked text")
        view.setMarkedText("", selectedRange: NSRange(location: 0, length: 0))
        view.unmarkText()
        guard await wait(until: { view.text == prefix && link.draft == prefix }) else { return }
        stage("candidate after cancellation")
        view.setMarkedText("pin", selectedRange: NSRange(location: 3, length: 0))
        guard view.markedTextRange != nil, view.text == prefix + "pin" else { return }
        view.insertText("拼")
        guard await wait(until: { link.draft == "Maple Leaf拼" && view.markedTextRange == nil }) else { return }
        view.selectedRange = NSRange(location: prefix.utf16.count, length: 1)
        view.setMarkedText("pin", selectedRange: NSRange(location: 3, length: 0))
        guard view.markedTextRange != nil, view.text == "Maple Leafpin" else { return }
        stage("pending composition on disconnect")
        link.background()
        guard link.draft == "Maple Leafpin" else { return }
        link.foreground()
        guard await wait(until: { link.control && link.composerDestination != nil }) else { return }
        guard link.draft == "Maple Leafpin" else { return }
        link.draft = "Maple Leaf"
        fullEditor = nil
        try? await Task.sleep(for: .milliseconds(800))
        stage("offline drafts")
        showingDrafts = true
        try? await Task.sleep(for: .seconds(1))
        guard showingDrafts, link.draft == "Maple Leaf", link.activePin == current else { return }
        showingDrafts = false
        stage("PASS")
    }
}
