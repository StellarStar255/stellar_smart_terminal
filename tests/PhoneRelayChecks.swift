// Injected into the isolated simulator target only. All sockets use loopback.
private enum TrialRoutes {
    static let desktop = "100.94.1.10"
    static let first = "100.94.1.11"
    static let second = "100.94.1.12"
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
        stage("automatic selection")
        await wait { self.control && self.currentRoute == first }
        precondition(saved?.host == home && draft == "An unsent note")
        precondition(currentRouteLabel == "Stellar Relay")
        rememberEndpoint(["desktopHost": home, "relayHosts": [first, second], "relayHops": [12, 15]])
        precondition(relayHops == [12, 15])
        rememberEndpoint(["desktopHost": home, "relayHosts": [first, second], "relayHops": [1, -1]])
        precondition(relayHops.isEmpty)
        stage("rapid path changes")
        let initial = socket!
        for _ in 0..<12 {
            routeChanged(initial, reachable: false)
            routeChanged(initial, reachable: true)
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
        stage("manual relay offline")
        TrialRoutes.offline = [second]
        socket?.cancel()
        await wait { !self.connected && self.autoRetry }
        precondition(reconnectPreview != nil && !control)
        precondition(saved?.candidates.map(\.host) == [second])
        TrialRoutes.offline = [first]
        stage("fallback to second relay")
        chooseRoute(nil)
        await wait { self.control && self.currentRoute == second && self.saved?.preferredRoute == nil }
        precondition(reconnectPreview == nil)
        TrialRoutes.offline = [first, second]
        stage("fallback to original")
        socket?.cancel()
        await wait { self.control && self.currentRoute == home }
        precondition(draft == "An unsent note" && saved?.host == home)
        disconnect()
        stage("PASS")
    }
}
