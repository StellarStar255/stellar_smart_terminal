// Injected into the isolated simulator target only. All sockets use loopback.
private enum TrialRoutes {
    static let desktop = "100.94.1.10"
    static let first = "100.94.1.11"
    static let second = "100.94.1.12"
    static var lowPower = false
    static var interruptNextLogin = false
    static var dropResumeProbe = false
    static var offline = Set<String>()
    static func local(_ url: URL) -> URL {
        let target = url.host!
        let ports = [desktop: SLOW_PORT, first: FAST_PORT, second: BACKUP_PORT]
        let port = offline.contains(target) ? DEAD_PORT : ports[target]!
        return URL(string: "wss://127.0.0.1:\(port)/")!
    }
}

extension Link {
    func runRelay() async {
        func stage(_ text: String) {
            try! text.write(to: URL.documentsDirectory.appending(path: "result"), atomically: true, encoding: .utf8)
        }
        func wait(_ ready: () -> Bool) async {
            for _ in 0..<250 {
                if ready() { return }
                try? await Task.sleep(for: .milliseconds(50))
            }
            preconditionFailure("timed out")
        }
        var window = RouteWindow()
        for value in [200, 205, 190] { window.add(value) }
        precondition(window.degraded && RouteWindow.worthSwitching(from: 200, to: 35))
        precondition(!RouteWindow.worthSwitching(from: 75, to: 35))
        window = RouteWindow()
        for value in [34, 450, 32, 33] { window.add(value) }
        precondition(!window.degraded)
        window.add(-1)
        window.add(-1)
        precondition(window.degraded && window.missing == 2)
        for _ in 0..<30 { window.add(25) }
        precondition(!window.degraded && window.samples.count == 24)
        let home = TrialRoutes.desktop
        let first = TrialRoutes.first
        let second = TrialRoutes.second
        stage("relay enrollment")
        connect(#"TEST_INVITATION"#)
        await wait { self.control && self.saved?.routes.count == 3 }
        precondition(saved?.host == home)
        draft = "An unsent note"
        stage("prefer healthy desktop despite faster relay handshake")
        await wait { self.latency != nil && self.routeTimes.count == 3 && !self.testingRoutes }
        precondition(currentRoute == home && candidateSocket == nil)
        stage("automatic selection")
        for _ in 0..<4 { heartbeats.add(450) }
        testRoutes(automatic: true)
        await wait { self.control && self.currentRoute == first }
        precondition(saved?.host == home && draft == "An unsent note")
        precondition(currentRouteLabel == "Stellar Relay")
        rememberEndpoint(["desktopHost": home, "relayHosts": [first, second], "relayHops": [12, 15]])
        precondition(relayHops == [12, 15])
        rememberEndpoint(["desktopHost": home, "relayHosts": [first, second], "relayHops": [1, -1]])
        precondition(relayHops.isEmpty)
        stage("desktop wins a close reconnect race")
        var nearby = saved!
        nearby.host = second
        nearby.relayHosts = [first]
        var winner: String?
        let race = ComputerDiscovery([nearby]) { found, done in
            if done { winner = found[nearby.pin]?.host }
        }
        race.begin()
        await wait { winner != nil }
        precondition(winner == second)
        stage("low power and low data acknowledgements")
        TrialRoutes.lowPower = true
        try? await Task.sleep(for: .milliseconds(650))
        TrialRoutes.lowPower = false
        stage("rapid path changes")
        let initial = socket!
        background()
        updatePath(initial, kind: "蜂窝网络", reachable: true, constrained: true)
        precondition(!testingRoutes && scheduledTest == nil && retestOnReturn)
        foreground()
        await wait { self.control }
        precondition(socket === initial && scheduledTest != nil && draft == "An unsent note")
        for i in 0..<12 {
            updatePath(initial, kind: "离线", reachable: false, constrained: false)
            let cellular = i.isMultiple(of: 2)
            updatePath(initial, kind: cellular ? "蜂窝网络" : "Wi-Fi", reachable: true, constrained: cellular)
            precondition(networkClass == (cellular ? "蜂窝网络" : "Wi-Fi") && constrainedPath == cellular)
            if cellular { precondition(economyRouting) }
            try? await Task.sleep(for: .milliseconds(35))
        }
        try? await Task.sleep(for: .milliseconds(3300))
        precondition(socket === initial && control && !testingRoutes && draft == "An unsent note")
        var v6 = saved!
        v6.host = "fd7a:115c:a1e0::10"
        v6.relayHosts = ["fd7a:115c:a1e0::11", first, "127.0.0.1"]
        precondition(v6.candidates.map(\.host) == [v6.host, "fd7a:115c:a1e0::11"])
        stage("measure without replacement")
        let live = socket
        testRoutes()
        await wait { !self.testingRoutes && self.routeTimes.count == 3 }
        precondition(socket === live && routeTimes[first]! < routeTimes[home]!)
        sending = true
        chooseRoute(home)
        precondition(socket === live && saved?.preferredRoute == nil)
        sending = false
        inputState = .mine
        chooseRoute(home)
        precondition(socket === live && saved?.preferredRoute == nil)
        inputState = .idle
        stage("busy test deferred")
        lastRouteTest = nil
        routeTimes = [:]
        sending = true
        scheduleRouteTest()
        await wait { self.routeReason.contains("空闲后测速") }
        precondition(routeTimes.isEmpty && socket === live)
        sending = false
        await wait { !self.testingRoutes && self.routeTimes.count == 3 }
        precondition(socket === live && supportsHandover)
        stage("offline candidate preserves original")
        TrialRoutes.offline = [second]
        chooseRoute(second)
        await wait { self.candidateSocket == nil }
        precondition(socket === live && control && saved?.preferredRoute == nil)
        TrialRoutes.offline = []
        stage("busy during preflight")
        chooseRoute(home)
        precondition(candidateSocket != nil && socket === live)
        sending = true
        await wait { self.candidateSocket == nil }
        sending = false
        precondition(socket === live && control && saved?.preferredRoute == nil && draft == "An unsent note")
        stage("transport lost after preflight")
        TrialRoutes.interruptNextLogin = true
        chooseRoute(second)
        await wait { !TrialRoutes.interruptNextLogin && self.control && self.currentRoute == first }
        precondition(saved?.preferredRoute == nil && draft == "An unsent note" && reconnectPreview == nil)
        stage("manual original")
        chooseRoute(home)
        await wait { self.control && self.currentRoute == home }
        rememberEndpoint(["desktopHost": home, "relayHosts": [first, second], "desktopPath": "DERP(ams)"])
        precondition(currentRouteLabel == "DERP(ams)")
        rememberEndpoint(["desktopHost": home, "relayHosts": [first, second], "desktopPath": "untrusted"])
        precondition(currentRouteLabel == "电脑原地址")
        stage("manual relay")
        supportsHandover = false // Older desktop with only pinned WebSocket support.
        chooseRoute(second)
        await wait { self.control && self.currentRoute == second }
        precondition(saved?.host == home && saved?.preferredRoute == second && supportsHandover)
        updatePath(initial, kind: "离线", reachable: false, constrained: true)
        precondition(routeDescription != "离线")
        stage("missing foreground probe with live output")
        let beforePause = socket
        background()
        let probeStart = ContinuousClock.now
        TrialRoutes.dropResumeProbe = true
        foreground()
        try? await Task.sleep(for: .milliseconds(400))
        precondition(!TrialRoutes.dropResumeProbe && !control && socket === beforePause)
        await wait { self.control && self.socket !== beforePause && self.currentRoute == second }
        precondition(probeStart.duration(to: .now) >= .seconds(2))
        precondition(saved?.preferredRoute == second && draft == "An unsent note")
        stage("manual relay offline")
        TrialRoutes.offline = [second]
        socket?.cancel()
        await wait { !self.connected && self.autoRetry }
        precondition(reconnectPreview != nil && !control)
        precondition(saved?.candidates.map(\.host) == [second])
        stage("failed retry keeps the same read-only preview")
        let preview = reconnectPreview
        let began = ContinuousClock.now
        // Fail the next login promptly. An OS-level connection timeout can
        // legitimately exceed the preview's six-second privacy deadline.
        TrialRoutes.offline = []
        TrialRoutes.interruptNextLogin = true
        await wait { !TrialRoutes.interruptNextLogin && self.attempts >= 2 && !self.connected }
        precondition(preview == reconnectPreview && !control)
        TrialRoutes.offline = [second]
        stage("read-only preview expires on its original deadline")
        await wait { self.reconnectPreview == nil }
        precondition((5...7).contains(Int(began.duration(to: .now).components.seconds)))
        await wait { self.canTryOtherRoutes }
        precondition(!control)
        stage("one-time recovery retains fixed preference")
        precondition(canTryOtherRoutes)
        tryOtherRoutesOnce()
        await wait { self.control && self.currentRoute == first }
        precondition(saved?.preferredRoute == second && !canTryOtherRoutes)
        TrialRoutes.offline = [first]
        socket?.cancel()
        await wait { !self.connected && self.autoRetry }
        stage("fallback to second relay")
        chooseRoute(nil)
        await wait { self.control && self.currentRoute == second && self.saved?.preferredRoute == nil }
        precondition(reconnectPreview == nil)
        TrialRoutes.offline = [first, second]
        stage("fallback to original")
        socket?.cancel()
        await wait { self.control && self.currentRoute == home }
        precondition(draft == "An unsent note" && saved?.host == home)
        TrialRoutes.offline = []
        lastSwitch = nil
        for _ in 0..<4 { heartbeats.add(450) }
        testRoutes(automatic: true)
        await wait { self.control && self.currentRoute == first && self.latency != nil }
        stage("slow relay returns to verified desktop before ordinary cooldown")
        lastSwitch = .now.advanced(by: .seconds(-12))
        heartbeats.add(1700)
        precondition(slowRelay)
        testRoutes(automatic: true)
        await wait { self.control && self.currentRoute == home }
        precondition(saved?.preferredRoute == nil && draft == "An unsent note")
        for index in 0..<ROUTE_CYCLES {
            stage("switch \(index)")
            let destination = index.isMultiple(of: 2) ? first : second
            chooseRoute(destination)
            await wait { self.control && self.currentRoute == destination }
            precondition(saved?.preferredRoute == destination && retiringSocket == nil && handover == nil)
            stage("reconnect \(index)")
            socket?.cancel()
            await wait { !self.connected && self.autoRetry }
            reconnect()
            await wait { self.control && self.currentRoute == destination }
            precondition(draft == "An unsent note" && reconnectPreview == nil && !sending)
        }
        disconnect()
        stage("PASS")
    }
}
