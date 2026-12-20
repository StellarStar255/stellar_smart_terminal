// Appended to an isolated copy of Link.swift by scripts/check_phone_simulator.py.
extension Link {
    func runChecks() async {
        let url = URL.documentsDirectory.appending(path: "result")
        func stage(_ value: String) { try! value.write(to: url, atomically: true, encoding: .utf8) }
        func until(_ predicate: () -> Bool) async {
            for _ in 0..<150 {
                if predicate() { return }
                try? await Task.sleep(for: .milliseconds(50))
            }
            preconditionFailure("Timed out")
        }
        if computers.isEmpty {
            stage("pairing")
            connect(#"TEST_INVITATION"#)
            await until { self.control && self.saved != nil && self.panes.count == 2 }
            prefer(saved!.pin)
            draft = "unfinished"
            flushDraft()
            // Validate the original single-record Keychain format after relaunch.
            let legacy = try! JSONEncoder().encode(saved!)
            precondition(SecItemUpdate(PairedComputer.query as CFDictionary,
                                       [kSecValueData as String: legacy] as CFDictionary) == errSecSuccess)
            disconnect()
            // The harness terminates the process as soon as it sees this marker.
            precondition(UserDefaults.standard.synchronize())
            stage("paired")
            return
        }
        stage("resume")
        precondition(preferredPin == saved!.pin)
        startOnce()
        await until { self.control && self.panes.count == 2 }
        precondition(draft == "unfinished" && restoredPane)
        let original = target
        let other = panes.first { $0.id != original }!
        let snapshot = screen!
        stage("reading")
        frozen = snapshot
        let point = UnitPoint(x: 0, y: 0.4)
        scrolled(to: point, target: target)
        type("blocked", to: target)
        key("return")
        submit()
        precondition(!sending && keystrokes.isEmpty)
        await until { self.newOutput }
        let firstUpdate = latestScreen
        await until { self.latestScreen != firstUpdate }
        precondition(frozen == snapshot && latestScreen != snapshot)
        choose(other)
        await until { self.target == other.id && !self.switching }
        precondition(frozen == nil && draft.isEmpty)
        select(original)
        await until { self.target == original && !self.switching }
        precondition(frozen == snapshot && readingAnchor == point && draft == "unfinished")
        let latest = latestScreen
        frozen = nil
        precondition(!newOutput && screen == latest && screen != snapshot)
        stage("foreground recovery")
        for _ in 0..<5 {
            frozen = screen
            await until { self.newOutput }
            background()
            precondition(screen == nil && frozen == nil && cursor == nil && !newOutput)
            foreground()
            await until { self.control && self.target == original }
            precondition(draft == "unfinished" && restoredPane)
        }
        stage("connection log")
        connectionTimeout()
        precondition(incidents.first?.cause == .timeout)
        retryRouteChanged(reachable: false)
        retryRouteChanged(reachable: true)
        await until { self.control && self.incidents.first?.seconds != nil }
        precondition(draft == "unfinished")
        let pin = saved!.pin
        disconnect()
        stage("missing process")
        UserDefaults.standard.set("ended", forKey: "lastPane." + pin)
        reconnect()
        await until { self.missingSession && !self.panes.isEmpty }
        precondition(waitingForTerminal && !control)
        key("return")
        precondition(!sending)
        select(original)
        await until { self.control && self.target == original }
        precondition(!missingSession && draft == "unfinished")
        for _ in 0..<10 { record(.network) }
        precondition(incidents.count == 8)
        clearIncidents()
        precondition(incidents.isEmpty)
        disconnect()
        stage("PASS")
    }
}
