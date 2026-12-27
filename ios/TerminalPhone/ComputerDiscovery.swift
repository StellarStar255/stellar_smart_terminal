import Foundation
import Network

extension Invite {
    var title: String { name.flatMap { $0.isEmpty ? nil : $0 } ?? host }

    var isTailscale: Bool { Self.networkKind(host) == .tailscale }

    // The original desktop stays in Keychain even after a relay wins.
    var routes: [String] {
        guard isTailscale else { return [host] }
        var result = [host]
        for ip in (relayHosts ?? []).prefix(3) where Self.networkKind(ip) == .tailscale &&
                ip.contains(":") == host.contains(":") && !result.contains(ip) {
            result.append(ip)
        }
        return result
    }

    var candidates: [Invite] {
        let hosts = routes
        if let preferredRoute, hosts.contains(preferredRoute), let chosen = moved(to: preferredRoute) {
            return [chosen]
        }
        return hosts.compactMap { moved(to: $0) }
    }

    func moved(to ip: String) -> Invite? {
        var copy = self
        copy.host = ip
        guard copy.endpoint != nil, Self.networkKind(ip) == Self.networkKind(host) else { return nil }
        return copy
    }
}

struct PaneCounts: Codable {
    let total: Int
    let waiting: Int
    let running: Int
    let failed: Int

    var label: String {
        var parts = ["\(total) 个终端"]
        if waiting > 0 { parts.append("\(waiting) 待操作") }
        if running > 0 { parts.append("\(running) 运行中") }
        if failed > 0 { parts.append("\(failed) 失败") }
        return parts.joined(separator: " · ")
    }
}

// Discovery is only a hint. Only an explicit status refresh requests counts,
// after verifying the paired certificate. It never resumes a terminal.
@MainActor
final class ComputerDiscovery {
    private var browser: NWBrowser?
    private static let maxConcurrent = 4
    var activeProbeCount: Int { probes.count }
    private var alternates: [String: Task<Void, Never>] = [:]
    var favoredHost: String?
    private var canResolve = false
    private var probeLimit = 0
    enum Remedy { case settings, identity, network }
    private(set) var remedy: Remedy = .network
    private(set) var failureHint: String?
    private var queued: [Invite] = []
    private var seen = Set<String>()
    private var limits: [String: Task<Void, Never>] = [:]
    private var probes: [String: NWConnection] = [:]
    private var timeout: Task<Void, Never>?
    private var online: [String: Invite] = [:]
    private var finished = false
    var report: ((String, PaneCounts) -> Void)?
    private var pending: Set<String> = []
    private let records: [Invite]
    private let result: ([String: Invite], Bool) -> Void

    init(_ records: [Invite], result: @escaping ([String: Invite], Bool) -> Void) {
        self.records = records
        self.result = result
    }

    func begin() {
        let lan = records.filter { Invite.networkKind($0.host) == .lan }
        let count = records.reduce(0) { $0 + $1.candidates.count }
        probeLimit = records.count + count
        canResolve = !lan.isEmpty || records.contains {
            $0.isTailscale && ($0.preferredRoute == nil || $0.preferredRoute == $0.host) && $0.magicDNS.map(Self.validDNS) == true
        }
        if !lan.isEmpty {
            let browser = NWBrowser(for: .bonjourWithTXTRecord(type: "_stellar-term._tcp", domain: "local."), using: .tcp)
            self.browser = browser
            browser.browseResultsChangedHandler = { [weak self] results, _ in
                Task { @MainActor in
                    for item in results {
                        guard case let .service(name, _, _, _) = item.endpoint,
                              case let .bonjour(txt) = item.metadata,
                              let ip = txt.dictionary["ip"],
                              let record = lan.first(where: { "st-" + $0.pin.prefix(20) == name }),
                              txt.dictionary["port"] == String(record.port),
                              let candidate = record.moved(to: ip) else { continue }
                        self?.alternate(candidate)
                    }
                }
            }
            browser.start(queue: .main)
        }
        // Probe the desktop and relays with the same pinned certificate.
        // Only the winning route is allowed to resume a terminal.
        for record in records {
            var candidates = record.candidates
            if record.pin == records.first?.pin, let favoredHost,
               let index = candidates.firstIndex(where: { $0.host == favoredHost }) {
                candidates.insert(candidates.remove(at: index), at: 0)
            }
            for candidate in candidates { probe(candidate) }
            if record.isTailscale, record.preferredRoute == nil || record.preferredRoute == record.host, let dns = record.magicDNS, Self.validDNS(dns) {
                Task { [weak self] in
                    // Keep one alternate per computer. Prefer a changed address
                    // in the saved family, otherwise try the other family.
                    let ip = await Task.detached { () -> String? in
                        let ipv6 = record.host.contains(":")
                        if let same = Self.resolve(dns, ipv6: ipv6), same != record.host,
                           record.moved(to: same) != nil { return same }
                        return Self.resolve(dns, ipv6: !ipv6)
                    }.value
                    if let ip, let candidate = record.moved(to: ip) { self?.alternate(candidate) }
                }
            }
        }
        let waves = max(1, (count + Self.maxConcurrent - 1) / Self.maxConcurrent)
        timeout = Task { [weak self] in
            try? await Task.sleep(for: .milliseconds(2600 + (waves - 1) * 1700))
            guard !Task.isCancelled else { return }
            self?.finish()
        }
    }

    nonisolated static func validDNS(_ name: String) -> Bool {
        name.hasSuffix(".ts.net") && name.utf8.count <= 253 &&
            name.utf8.allSatisfy { (97...122).contains($0) || (48...57).contains($0) || $0 == 45 || $0 == 46 }
    }

    private nonisolated static func resolve(_ name: String, ipv6: Bool) -> String? {
        var hints = addrinfo()
        hints.ai_family = ipv6 ? AF_INET6 : AF_INET
        var list: UnsafeMutablePointer<addrinfo>?
        guard getaddrinfo(name + ".", nil, &hints, &list) == 0, let list else { return nil }
        defer { freeaddrinfo(list) }
        var buffer = [CChar](repeating: 0, count: Int(INET6_ADDRSTRLEN))
        guard getnameinfo(list.pointee.ai_addr, list.pointee.ai_addrlen, &buffer, socklen_t(buffer.count),
                          nil, 0, NI_NUMERICHOST) == 0 else { return nil }
        return String(cString: buffer)
    }

    // Give the last authenticated address a head start over discovery hints.
    private func alternate(_ record: Invite) {
        guard !finished, online[record.pin] == nil, let original = records.first(where: { $0.pin == record.pin }),
              original.host != record.host else { return }
        if probes[record.pin + original.host] == nil { probe(record); return }
        guard alternates[record.pin] == nil else { return }
        alternates[record.pin] = Task { [weak self] in
            do { try await Task.sleep(for: .milliseconds(250)) } catch { return }
            self?.alternates[record.pin] = nil
            self?.probe(record)
        }
    }

    private func probe(_ record: Invite) {
        let key = record.pin + record.host
        guard !finished, online[record.pin] == nil, seen.count < probeLimit,
              record.endpoint != nil, seen.insert(key).inserted else { return }
        queued.append(record)
        drain()
    }

    private func drain() {
        while !finished && probes.count < Self.maxConcurrent && !queued.isEmpty {
            let record = queued.removeFirst()
            if online[record.pin] == nil { connect(record) }
        }
    }

    private func release(_ key: String, _ ws: NWConnection) {
        guard !finished, probes[key] === ws else { return }
        probes[key] = nil
        limits.removeValue(forKey: key)?.cancel()
        ws.cancel()
        drain()
        if pending.remove(key) != nil { publish() }
        if !canResolve && probes.isEmpty && queued.isEmpty { finish() }
    }

    private func connect(_ record: Invite) {
        guard let url = record.endpoint else { return }
        let key = record.pin + record.host
        let pin = CertificatePin()
        let ws = pin.connection(to: url, fingerprint: record.pin)
        probes[key] = ws
        let budget = records.count > Self.maxConcurrent && record.pin != records.first?.pin ? 1600 : 2500
        limits[key] = Task { [weak self, weak ws] in
            do { try await Task.sleep(for: .milliseconds(budget)) } catch { return }
            if let ws { self?.release(key, ws) }
        }
        ws.stateUpdateHandler = { [weak self, weak ws] state in
            switch state {
            case .failed, .waiting, .cancelled:
                Task { @MainActor in
                    guard let self, let ws, self.probes[key] === ws else { return }
                    if pin.matched == false {
                        self.remedy = .identity
                        self.failureHint = "证书与配对记录不符，请核对地址和电脑身份"
                    } else if ws.currentPath?.unsatisfiedReason == .localNetworkDenied {
                        self.remedy = .settings
                        self.failureHint = "请在 iPhone 设置中允许访问本地网络"
                    } else if case .waiting(.posix(.ECONNREFUSED)) = state {
                        self.failureHint = "连接被拒绝，请检查共享开关和端口"
                    } else if case .failed(.posix(.ECONNREFUSED)) = state {
                        self.failureHint = "连接被拒绝，请检查共享开关和端口"
                    } else if case .waiting = state {
                        self.failureHint = "网络暂不可达，请检查 Wi-Fi 或 Tailscale"
                        return
                    }
                    self.release(key, ws)
                }
                return
            case .ready where pin.matched == true: break
            default: return
            }
            Task { @MainActor in
                guard let self, !self.finished, let ws, self.probes[key] === ws else { return }
                guard self.online[record.pin] == nil else { self.release(key, ws); return }
                // A relay may win a TLS handshake by a few milliseconds while
                // adding a slower forwarding hop to every interactive request.
                if self.report == nil, let desktop = self.records.first(where: { $0.pin == record.pin }),
                   desktop.preferredRoute == nil, desktop.routes.dropFirst().contains(record.host),
                   self.probes[record.pin + desktop.host] != nil {
                    try? await Task.sleep(for: .milliseconds(200))
                    guard !self.finished, self.probes[key] === ws else { return }
                    guard self.online[record.pin] == nil, case .ready = ws.state else {
                        self.release(key, ws)
                        return
                    }
                }
                self.online[record.pin] = record
                if self.report != nil { self.query(record, on: ws) }
                else { self.release(key, ws) }
                self.publish()
            }
        }
        ws.start(queue: .main)
    }

    private func publish() {
        guard !finished else { return }
        if online.count == records.count && pending.isEmpty { finish() }
        else { result(online, false) }
    }

    private func query(_ record: Invite, on ws: NWConnection) {
        guard let data = try? JSONEncoder().encode(["overview": record.secret]) else { return }
        let key = record.pin + record.host
        pending.insert(key)
        let metadata = NWProtocolWebSocket.Metadata(opcode: .text)
        let context = NWConnection.ContentContext(identifier: "overview", metadata: [metadata])
        ws.send(content: data, contentContext: context, isComplete: true, completion: .idempotent)
        ws.receiveMessage { [weak self, weak ws] data, _, _, _ in
            Task { @MainActor in
                guard let self, !self.finished, let ws, self.probes[key] === ws else { return }
                if let data, let counts = try? JSONDecoder().decode([String: PaneCounts].self, from: data)["overview"] {
                    self.report?(record.pin, counts)
                }
                self.release(key, ws)
            }
        }
    }

    private func finish() {
        guard !finished else { return }
        cancel()
        result(online, true)
    }

    func cancel() {
        finished = true
        timeout?.cancel()
        for task in alternates.values { task.cancel() }
        alternates.removeAll()
        browser?.cancel()
        for probe in probes.values { probe.cancel() }
        probes.removeAll()
        for limit in limits.values { limit.cancel() }
        limits.removeAll()
        queued.removeAll()
        pending.removeAll()
    }
}
