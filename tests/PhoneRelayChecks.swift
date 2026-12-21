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
        stage("manual original")
        chooseRoute(home)
        await wait { self.control && self.currentRoute == home }
        stage("manual relay")
        chooseRoute(second)
        await wait { self.control && self.currentRoute == second }
        precondition(saved?.host == home && saved?.preferredRoute == second)
        stage("manual relay offline")
        TrialRoutes.offline = [second]
        socket?.cancel()
        await wait { !self.connected && self.autoRetry }
        precondition(saved?.candidates.map(\.host) == [second])
        TrialRoutes.offline = [first]
        stage("fallback to second relay")
        chooseRoute(nil)
        await wait { self.control && self.currentRoute == second && self.saved?.preferredRoute == nil }
        TrialRoutes.offline = [first, second]
        stage("fallback to original")
        socket?.cancel()
        await wait { self.control && self.currentRoute == home }
        precondition(draft == "An unsent note" && saved?.host == home)
        disconnect()
        stage("PASS")
    }
}
