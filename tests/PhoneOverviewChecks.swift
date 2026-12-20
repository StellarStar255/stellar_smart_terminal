// Injected only into the simulator harness. Exercise the real sheet and polling task.
extension Console {
    func checkOverview() async {
        let result = URL.documentsDirectory.appending(path: "result")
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
        stage("attention switch")
        attentionPin = current
        showingAttention = false
        guard await wait(until: { link.activePin == current && link.control && showingAttention }) else { return }
        showingAttention = false
        try? await Task.sleep(for: .milliseconds(700))
        immersive = true
        snapshot = link.screen ?? ""
        linesVisible = true
        try? await Task.sleep(for: .milliseconds(800))
        guard immersive && linesVisible && !snapshot.isEmpty else { return }
        linesVisible = false
        guard await wait(until: { snapshot.isEmpty }) else { return }
        immersive = false
        stage("PASS")
    }
}
