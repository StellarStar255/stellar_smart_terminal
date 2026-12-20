// Appended to an isolated copy of Link.swift by scripts/check_phone_simulator.py.
extension Link {
    func startSceneCheck() {
        guard !didStart else { return }
        didStart = true
        Task { await runChecks(scene: true) }
    }

    func runChecks(scene: Bool = false) async {
        let url = URL.documentsDirectory.appending(path: "result")
        func stage(_ value: String) { try! value.write(to: url, atomically: true, encoding: .utf8) }
        func until(_ predicate: () -> Bool) async {
            for _ in 0..<300 {
                if predicate() { return }
                try? await Task.sleep(for: .milliseconds(50))
            }
            preconditionFailure("Timed out")
        }
        if computers.isEmpty {
            stage("pairing")
            connect(#"TEST_INVITATION"#)
            await until { self.control && self.saved != nil && self.panes.count == 2 }
            if scene {
                // The harness backgrounds the real Console via another simulator app.
                draft = "Orchard"
                for i in 0..<8 {
                    let previous = socket
                    let initial = screen!
                    frozen = initial
                    await until { self.newOutput }
                    stage("cycle" + String(i))
                    await until { self.socket !== previous && self.control && self.screen != nil }
                    precondition(draft == "Orchard" && frozen == initial && !missingSession)
                    frozen = nil
                }
                disconnect()
                stage("PASS")
                return
            }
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
        stage("scrollback")
        precondition(canReadHistory)
        loadHistory()
        await until { self.history != nil }
        precondition(history?.rows.count == 126)
        loadHistory()
        await until { !self.loadingHistory }
        precondition(history!.rows.count == 246)
        loadHistory()
        await until { !self.loadingHistory }
        let all = history!
        precondition(all.before.isEmpty && all.rows.first == "Birch row 0")
        precondition(ScreenSearch.destination(.command, in: all) == 200)
        precondition(ScreenSearch.destination(.error, in: all) == 245)
        precondition(ScreenSearch.destination(.prompt, in: all) == 246)
        precondition(ScreenSearch.matches(all.text, query: "Birch row").count == 245)
        resetHistory()
        let output = NSMutableAttributedString(string: "树🌳\nABC")
        TerminalColors.apply([[5, 3, 0xf03030, -1], [Int.max, 9, 0, 0]], source: "树🌳  ABC", to: output)
        precondition(output.attribute(.foregroundColor, at: 4, effectiveRange: nil) != nil)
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
            let pause = frozen
            scrolled(to: point, target: original)
            await until { self.newOutput }
            background()
            precondition(screen == nil && frozen == nil && cursor == nil && !newOutput)
            foreground()
            await until { self.control && self.target == original }
            precondition(draft == "unfinished" && restoredPane && frozen == pause && readingAnchor == point)
            frozen = nil
        }
        stage("lost heartbeat and route change")
        let ws = socket!
        pingStarted = ContinuousClock.now.advanced(by: .seconds(-6))
        ping(ws)
        precondition(slowResponse && pingStarted!.duration(to: .now) < .seconds(1))
        await until { self.pingStarted == nil }
        routeChanged(ws, reachable: false)
        routeChanged(ws, reachable: true)
        await until { self.pingStarted == nil }
        precondition(socket === ws && connectionEvents.contains { $0.detail == "进入后台" })
        stage("connection log")
        connectionTimeout()
        precondition(incidents.first?.cause == .timeout)
        retryRouteChanged(reachable: false)
        retryRouteChanged(reachable: true)
        await until { self.control && self.incidents.first?.seconds != nil }
        precondition(draft == "unfinished")
        precondition(incidents.first?.retries == 1)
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
        stage("multiple computers")
        let shortcut = shortcut(for: panes.first { $0.id == original }!)!
        toggleShortcut(shortcut)
        precondition(projectLinks.contains(shortcut))
        disconnect()
        connect(#"OTHER_INVITATION"#)
        await until { self.control && self.computers.count == 2 }
        let second = saved!
        precondition(second.pin != pin && draft.isEmpty)
        let secondSocket = socket
        refreshComputers()
        await until { !self.searching }
        precondition(summary(for: computers.first { $0.pin == pin }!)?.total == 2)
        precondition(socket === secondSocket && control && summary(for: second)?.total == 2)
        let secondSnapshot = screen!
        frozen = secondSnapshot
        scrolled(to: point, target: target)
        openProject(shortcut)
        await until { self.control && self.projectFilter == shortcut }
        precondition(activePin == pin && target == original && draft == "unfinished")
        precondition(matchingPanes("").map(\.id) == [original])
        clearProjectFilter()
        toggleShortcut(shortcut)
        precondition(projectLinks.isEmpty && matchingPanes("").count == 2)
        switchComputer(second.pin)
        await until { self.control && self.activePin == second.pin }
        precondition(frozen == secondSnapshot && readingAnchor == point && draft.isEmpty)
        frozen = nil
        for _ in 0..<10 { record(.network) }
        precondition(incidents.count == 8)
        clearIncidents()
        precondition(incidents.isEmpty && connectionEvents.isEmpty)
        disconnect()
        stage("PASS")
    }
}
