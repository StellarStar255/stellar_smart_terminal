import Foundation
import Network

extension Invite {
    var title: String { name.flatMap { $0.isEmpty ? nil : $0 } ?? host }

    var isTailscale: Bool {
        var ip = in_addr()
        return inet_pton(AF_INET, host, &ip) == 1 && UInt32(bigEndian: ip.s_addr) >> 22 == 0x191
    }

    func moved(to ip: String) -> Invite? {
        var copy = self
        copy.host = ip
        guard copy.endpoint != nil, copy.isTailscale == isTailscale,
              (ip == "127.0.0.1") == (host == "127.0.0.1") else { return nil }
        return copy
    }
}

// A discovery result is only a hint. Probe the pinned TLS endpoint without
// sending any pairing credential, command or terminal data.
@MainActor
final class ComputerDiscovery {
    private var browser: NWBrowser?
    private var probes: [String: NWConnection] = [:]
    private var timeout: Task<Void, Never>?
    private var online: [String: Invite] = [:]
    private var finished = false
    private let records: [Invite]
    private let result: ([String: Invite], Bool) -> Void

    init(_ records: [Invite], result: @escaping ([String: Invite], Bool) -> Void) {
        self.records = records
        self.result = result
    }

    func begin() {
        let lan = records.filter { !$0.isTailscale && $0.host != "127.0.0.1" }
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
                        self?.probe(candidate)
                    }
                }
            }
            browser.start(queue: .main)
        }
        for record in records {
            probe(record)
            if record.isTailscale, let dns = record.magicDNS, Self.validDNS(dns) {
                Task { [weak self] in
                    let ip = await Task.detached { Self.resolve(dns) }.value
                    if let ip, let candidate = record.moved(to: ip) { self?.probe(candidate) }
                }
            }
        }
        timeout = Task { [weak self] in
            try? await Task.sleep(for: .milliseconds(2600))
            guard !Task.isCancelled else { return }
            self?.finish()
        }
    }

    nonisolated static func validDNS(_ name: String) -> Bool {
        name.hasSuffix(".ts.net") && name.utf8.count <= 253 &&
            name.utf8.allSatisfy { (97...122).contains($0) || (48...57).contains($0) || $0 == 45 || $0 == 46 }
    }

    private nonisolated static func resolve(_ name: String) -> String? {
        var hints = addrinfo()
        hints.ai_family = AF_INET
        var list: UnsafeMutablePointer<addrinfo>?
        guard getaddrinfo(name + ".", nil, &hints, &list) == 0, let list else { return nil }
        defer { freeaddrinfo(list) }
        var buffer = [CChar](repeating: 0, count: Int(INET_ADDRSTRLEN))
        guard getnameinfo(list.pointee.ai_addr, list.pointee.ai_addrlen, &buffer, socklen_t(buffer.count),
                          nil, 0, NI_NUMERICHOST) == 0 else { return nil }
        return String(cString: buffer)
    }

    private func probe(_ record: Invite) {
        let key = record.pin + record.host
        guard !finished, online[record.pin] == nil, probes[key] == nil,
              probes.count < records.count * 2, let url = record.endpoint else { return }
        let pin = CertificatePin()
        let ws = pin.connection(to: url, fingerprint: record.pin)
        probes[key] = ws
        ws.stateUpdateHandler = { [weak self, weak ws] state in
            guard case .ready = state, pin.matched == true else { return }
            Task { @MainActor in
                guard let self, !self.finished, let ws, self.probes[key] === ws else { return }
                ws.cancel()
                self.online[record.pin] = record
                if self.online.count == self.records.count { self.finish() }
                else { self.result(self.online, false) }
            }
        }
        ws.start(queue: .main)
    }

    private func finish() {
        guard !finished else { return }
        cancel()
        result(online, true)
    }

    func cancel() {
        finished = true
        timeout?.cancel()
        browser?.cancel()
        for probe in probes.values { probe.cancel() }
        probes.removeAll()
    }
}
