import CryptoKit
import Foundation
import Network
import SwiftUI
import UIKit
import Security
import UserNotifications

struct Invite: Codable {
    let v: Int
    var host: String
    let port: UInt16
    let pin: String
    let secret: String
    var name: String?
    var magicDNS: String?
    var relayHosts: [String]?
    var preferredRoute: String?

    var address: String { host.contains(":") ? "[\(host)]:\(port)" : "\(host):\(port)" }

    enum NetworkKind { case lan, tailscale, loopback }

    static func networkKind(_ host: String) -> NetworkKind? {
        guard !host.contains("\0"), !host.contains("%") else { return nil }
        var v4 = in_addr()
        if inet_pton(AF_INET, host, &v4) == 1 {
            let ip = UInt32(bigEndian: v4.s_addr)
            if host == "127.0.0.1" { return .loopback }
            if ip >> 22 == 0x191 { return .tailscale }
            if ip >> 24 == 10 || ip >> 20 == 0xac1 || ip >> 16 == 0xc0a8 { return .lan }
            return nil
        }
        var v6 = in6_addr()
        guard inet_pton(AF_INET6, host, &v6) == 1 else { return nil }
        let bytes = withUnsafeBytes(of: v6) { Array($0) }
        if bytes.starts(with: [0xfd, 0x7a, 0x11, 0x5c, 0xa1, 0xe0]) { return .tailscale }
        if bytes.first == 0xfd { return .lan }
        if host == "::1" { return .loopback }
        return nil
    }

    var endpoint: URL? {
        guard v == 1, port != 0, pin.count == 64, secret.count == 43,
              Self.networkKind(host) != nil else { return nil }
        return URL(string: "wss://\(address)/")
    }
}

// Trust only the certificate carried by this invitation. Never
// send an invitation on a redirected URL or a connection without a pin check.
final class CertificatePin: @unchecked Sendable {
    private let lock = NSLock()
    private var result: Bool?
    var matched: Bool? { lock.withLock { result } }

    func connection(to url: URL, fingerprint: String, verifying: (() -> Void)? = nil) -> NWConnection {
        let tls = NWProtocolTLS.Options()
        sec_protocol_options_set_min_tls_protocol_version(tls.securityProtocolOptions, .TLSv12)
        sec_protocol_options_set_verify_block(tls.securityProtocolOptions, { [self] _, trust, complete in
            verifying?()
            let reference = sec_trust_copy_ref(trust).takeRetainedValue()
            let leaf = (SecTrustCopyCertificateChain(reference) as? [SecCertificate])?.first
            let valid = leaf.map {
                SHA256.hash(data: SecCertificateCopyData($0) as Data)
                    .map { String(format: "%02x", $0) }.joined() == fingerprint
            } ?? false
            lock.withLock { result = valid }
            complete(valid)
        }, .main)
        let parameters = NWParameters(tls: tls)
        let webSocket = NWProtocolWebSocket.Options()
        // Network.framework emits an unbracketed IPv6 Host by default,
        // which prevents Qt from parsing the WebSocket upgrade request.
        if let host = url.host, host.contains(":"), let port = url.port {
            let literal = host.trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
            webSocket.setAdditionalHeaders([(name: "Host", value: "[\(literal)]:\(port)")])
        }
        webSocket.autoReplyPing = true
        webSocket.maximumMessageSize = 1024 * 1024
        parameters.defaultProtocolStack.applicationProtocols.insert(webSocket, at: 0)
        return NWConnection(to: .url(url), using: parameters)
    }
}

private enum PairedComputer {
    static var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "StellarTerminal.Pairing",
         kSecAttrAccount as String: "computer"]
    }

    // Keep the original Keychain account. A legacy item remains untouched until
    // the next successful edit. Never overwrite a locked or unreadable item.
    static func read() -> [Invite]? {
        var request = query
        request[kSecReturnData as String] = true
        var result: CFTypeRef?
        let status = SecItemCopyMatching(request as CFDictionary, &result)
        if status == errSecItemNotFound { return [] }
        guard status == errSecSuccess, let data = result as? Data else { return nil }
        let decoder = JSONDecoder()
        if let records = try? decoder.decode([Invite].self, from: data) { return records }
        return (try? decoder.decode(Invite.self, from: data)).map { [$0] }
    }

    static func edit(_ record: Invite, removing: Bool = false) -> [Invite]? {
        guard var records = read() else { return nil }
        records.removeAll { $0.pin == record.pin }
        if !removing { records.insert(record, at: 0) }
        guard records.isEmpty ? remove() : save(records) else { return nil }
        return records
    }

    private static func save(_ records: [Invite]) -> Bool {
        guard let data = try? JSONEncoder().encode(records) else { return false }
        var attributes: [String: Any] = [kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly]
        let result = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
        if result != errSecItemNotFound { return result == errSecSuccess }
        attributes.merge(query) { old, _ in old }
        return SecItemAdd(attributes as CFDictionary, nil) == errSecSuccess
    }

    private static func remove() -> Bool {
        let result = SecItemDelete(query as CFDictionary)
        return result == errSecSuccess || result == errSecItemNotFound
    }
}

struct PhoneEvent: Identifiable, Equatable {
    let id: String
    let target: String
    let title: String
    let kind: String
    let date: Date

    init?(_ item: [String: String]) {
        guard let id = item["id"], let target = item["target"], let kind = item["kind"],
              let seconds = Double(item["time"] ?? "") else { return nil }
        self.id = id
        self.target = target
        self.date = Date(timeIntervalSince1970: seconds)
        self.kind = kind
        switch kind {
        case "waiting": title = "终端可能正在等待确认"
        case "idle": title = "输出停顿"
        case "alert": title = "终端触发了提醒规则"
        default: return nil
        }
    }
}

struct CodexProfile: Identifiable, Equatable {
    let id: String
    let port: String
    let full: Bool

    var title: String {
        let proxy = port.isEmpty ? "默认网络" : "代理 " + port
        return proxy + (full ? " · 完全访问" : " · 默认权限")
    }
}

struct Project: Identifiable, Equatable {
    let id: String
    let name: String
}

struct SharedWindow: Identifiable, Equatable {
    let id: String
    let name: String
    let project: String
    let number: Int
    var title: String { "\(number). \(name)" }
}

struct Pane: Identifiable {
    let session: String
    var state: String = "idle"
    var unread = false
    var activity: String? {
        switch state {
        case "waiting": "等待操作"
        case "output": "正在输出"
        case "submitted": "已提交"
        case "running": "命令运行中"
        case "done": "命令已完成"
        case "failed": "命令失败"
        case "ended": "命令已结束"
        default: nil
        }
    }
    let id: String
    let name: String
    // Desktop composes window · tab · split. Keep the original for search and copy.
    var listName: String { listParts.name }

    fileprivate var listParts: (name: String, short: String, detail: String?) {
        let prefix = window + " · "
        guard !window.isEmpty, name.hasPrefix(prefix) else { return (name, name, nil) }
        let rest = String(name.dropFirst(prefix.count))
        guard let separator = rest.range(of: " · ", options: .backwards) else { return (name, name, nil) }
        var tab = String(rest[..<separator.lowerBound])
        let split = String(rest[separator.upperBound...])
        guard !tab.isEmpty, !split.isEmpty else { return (name, name, nil) }
        // Desktop limits the tab to 48 characters, sometimes cutting the folder name.
        let suffix = "-" + project
        if !project.isEmpty, tab.hasSuffix(suffix) {
            tab.removeLast(suffix.count)
        } else if !project.isEmpty, tab.unicodeScalars.count == 48,
                  let dash = tab.indices.first(where: { index in
                      tab[index] == "-" && suffix.hasPrefix(String(tab[index...])) &&
                          (window.hasPrefix(String(tab[..<index]) + suffix) || tab[..<index].hasSuffix(")"))
                  }) {
            tab = String(tab[..<dash])
        }
        guard !tab.isEmpty else { return (rest, rest, nil) }
        let ending = split == "1" ? "" : " · " + split
        let original = tab + ending
        // Only move recognized preset labels. Arbitrary parenthesized text is part of the title.
        guard let start = tab.range(of: " (", options: .backwards), start.lowerBound != tab.startIndex,
              tab.hasSuffix(")") else { return (original, original, nil) }
        let options = tab[start.upperBound...].dropLast().lowercased().components(separatedBy: " & ")
        var details: [String] = []
        for option in options {
            if option == "full access" { details.append("完全访问") }
            else if option == "with proxy" { details.append("代理") }
            else if option.hasPrefix("with proxy "), let port = UInt16(option.dropFirst(11)), port > 0 {
                details.append("代理 \(port)")
            } else { return (original, original, nil) }
        }
        return (original, String(tab[..<start.lowerBound]) + ending, details.joined(separator: " · "))
    }

    var window = ""
    var windowID = ""
    var project = ""
    var projectID = ""
    var launchFolder: String?
    var occupiedByOther = false
    var inputStatus: String?
    static func ownership(_ row: [String: String]) -> String? {
        switch row["inputState"] {
        case "mine": return "本机输入中"
        case "busy": return String((row["inputOwner"] ?? "其他设备").prefix(60)) + " 操作中"
        case "released": return "已保留输入行"
        default: return nil
        }
    }
}

struct PaneGroup: Identifiable {
    let id: String
    let title: String
    var panes: [Pane]
}

// Heartbeat RTT and pinned handshake duration are different measurements.
// Compare handshakes with one another. Heartbeats decide when to re-test.
struct RouteWindow {
    private(set) var samples: [Int] = []
    mutating func add(_ ms: Int) { samples = Array((samples + [ms]).suffix(24)) }
    var missing: Int { samples.filter { $0 < 0 }.count }
    var median: Int? {
        let values = samples.filter { $0 > 0 }.sorted()
        return values.isEmpty ? nil : values[values.count / 2]
    }
    var jitter: Int {
        let ok = samples.suffix(6).filter { $0 > 0 }
        guard ok.count > 1 else { return 0 }
        return zip(ok, ok.dropFirst()).map { abs($0 - $1) }.reduce(0, +) / (ok.count - 1)
    }
    var degraded: Bool {
        let recent = samples.suffix(4)
        let baseline = samples.filter { $0 > 0 }.min() ?? 100
        let limit = max(130, min(160, baseline * 2))
        return recent.filter { $0 >= limit }.count >= 3 || recent.filter { $0 < 0 }.count >= 2 ||
            (recent.count == 4 && jitter >= 95 && recent.filter { $0 >= 130 }.count >= 2)
    }
    func score(_ latest: Int) -> Int {
        guard latest > 0 else { return Int.max }
        let recent = samples.suffix(4)
        let typical = recent.filter { $0 > 0 }.sorted()
        let typicalMS = typical.isEmpty ? latest : typical[typical.count / 2]
        return (latest * 3 + typicalMS) / 4 + min(120, jitter / 4) + recent.filter { $0 < 0 }.count * 100
    }
    var needsRelayRecovery: Bool {
        guard let latest = samples.last else { return false }
        return latest >= 1000 || (samples.count >= 2 && samples.suffix(2).allSatisfy { $0 < 0 || $0 >= 350 })
    }
    static func worthSwitching(from old: Int, to new: Int) -> Bool {
        old > 0 && new > 0 && old - new >= 55 && new * 100 <= old * 70
    }
}

@MainActor
final class Link: ObservableObject {
    static let initialStatus = "在电脑上打开「终端 → 手机连接当前终端」"
    enum ConnectionIssue {
        case localAccess, pairing, service, network, timeout
    }
    @Published private(set) var issue: ConnectionIssue?
    private(set) var attemptedAddress = ""
    private(set) var attemptedTailscale = false
    @Published var status = Link.initialStatus
    @Published var code = ""
    @Published var screen: String?
    @Published private(set) var newOutput = false
    private var liveFrame: (text: String, cursor: Int?, colors: [[Int]])?
    private(set) var colors: [[Int]] = []
    private var frozenColors: [[Int]] = []
    var visibleColors: [[Int]] { frozen == nil ? colors : frozenColors }
    private var readingMetadata: NSDictionary?
    private static let readingLifetime: TimeInterval = 30 * 60
    private struct Bookmark {
        let key: DraftKey
        let text: String
        let anchor: UnitPoint
        let colors: [[Int]]
        let expires: ContinuousClock.Instant
    }
    private var bookmarkExpiry: Task<Void, Never>?
    private func purgeBookmarks() {
        bookmarks.removeAll { $0.expires <= .now }
        bookmarkExpiry?.cancel()
        guard let deadline = bookmarks.map(\.expires).min() else { return }
        bookmarkExpiry = Task { [weak self] in
            do { try await ContinuousClock().sleep(until: deadline) } catch { return }
            self?.purgeBookmarks()
        }
    }
    private var bookmarks: [Bookmark] = []
    private(set) var readingAnchor: UnitPoint?
    var latestScreen: String? { liveFrame?.text ?? screen }

    func scrolled(to anchor: UnitPoint, target id: String) {
        if id == target && frozen != nil { readingAnchor = anchor }
    }

    // Never persist terminal output. Only reapply a position to an identical
    // authenticated frame of the same process after a cold launch.
    private struct ReadingPosition: Codable {
        let key: String
        let digest: Data
        let x, y: Double
        let date: Date
    }
    private static let positionKey = "phoneReadingPosition"
    private static func positionID(_ key: DraftKey) -> String {
        routeHash(key.computer + "." + key.pane)
    }

    private func checkpointReading() {
        let defaults = UserDefaults.standard
        defaults.removeObject(forKey: Self.positionKey)
        guard let key = draftKey, key.persistent, key.computer == current?.pin,
              let frozen, let anchor = readingAnchor, !inlineHistory,
              frozen.utf8.count <= 512 * 1024 else { return }
        let position = ReadingPosition(key: Self.positionID(key),
                                       digest: Data(SHA256.hash(data: Data(frozen.utf8))),
                                       x: anchor.x, y: anchor.y, date: Date())
        defaults.set(try? JSONEncoder().encode(position), forKey: Self.positionKey)
    }

    private func restorePosition(_ text: String, session: String?) {
        let defaults = UserDefaults.standard
        guard let data = defaults.data(forKey: Self.positionKey) else { return }
        defaults.removeObject(forKey: Self.positionKey)
        guard frozen == nil, restoredPane, !missingSession, let key = draftKey,
              key.persistent, key.computer == current?.pin, key.pane == session,
              let position = try? JSONDecoder().decode(ReadingPosition.self, from: data),
              (0...Self.readingLifetime).contains(-position.date.timeIntervalSinceNow),
              position.key == Self.positionID(key), (0...1).contains(position.x),
              (0...1).contains(position.y), text.utf8.count <= 512 * 1024,
              position.digest == Data(SHA256.hash(data: Data(text.utf8))) else { return }
        frozen = text
        readingAnchor = UnitPoint(x: position.x, y: position.y)
    }

    private func saveReading(since: ContinuousClock.Instant = .now) {
        if let key = draftKey, let text = frozen, text.utf8.count <= 512 * 1024 {
            bookmarks.removeAll { $0.key == key }
            bookmarks.insert(Bookmark(key: key, text: text, anchor: readingAnchor ?? .topLeading,
                                      colors: frozenColors, expires: since.advanced(by: .seconds(Self.readingLifetime))), at: 0)
            bookmarks = Array(bookmarks.prefix(6))
            purgeBookmarks()
        }
    }

    private func switchReading(to session: String?, id: String) {
        saveReading()
        frozen = nil
        bookmarks.removeAll { item in
            item.expires <= .now || (item.key.computer == draftComputer && !panes.contains { $0.session == item.key.pane })
        }
        guard !missingSession, let session, let index = bookmarks.firstIndex(where: {
            $0.key.computer == draftComputer && $0.key.pane == session
        }), panes.contains(where: { $0.id == id && $0.session == session }) else { return }
        let item = bookmarks.remove(at: index)
        frozen = item.text
        frozenColors = item.colors
        readingAnchor = item.anchor
    }

    private func holdFrame(_ text: String, reply: [String: Any]) -> Bool {
        guard let frozen else { return false }
        liveFrame = (text, reply["cursor"] as? Int, reply["colors"] as? [[Int]] ?? [])
        if !newOutput && text != frozen { newOutput = true }
        var metadata = reply
        for key in ["screen", "cursor", "colors", "frameID", "remaining"] { metadata[key] = nil }
        let next = metadata as NSDictionary
        if readingMetadata == next {
            // Wheel frames redraw the viewport, not the pane list, permissions
            // and input state. Always process metadata changes in full.
            if remoteScrolling, let liveFrame {
                colors = liveFrame.colors
                cursor = liveFrame.cursor
                screen = text
            }
            return true
        }
        readingMetadata = next
        return false
    }

    @Published var frozen: String? {
        didSet {
            guard frozen != nil else {
                if inlineHistory { resetHistory() }
                if let frame = liveFrame { screen = frame.text; cursor = frame.cursor; colors = frame.colors }
                frozenColors = []
                readingMetadata = nil
                liveFrame = nil
                newOutput = false
                readingAnchor = nil
                return
            }
            frozenColors = colors
            keystrokes.removeAll()
            pendingText?.interrupted = true
            pendingReturn?.cancel()
            resendRequest = nil
        }
    }
    @Published private(set) var cursor: Int?
    private var keystrokes: [[String: String]] = []
    private var lastTyped: ContinuousClock.Instant?
    private var typingTicket: String?
    private var typingTarget: String?
    var streaming: Bool { typingTarget != nil }
    @Published var waitingForTerminal = false
    private(set) var restoredPane = false
    @Published private(set) var missingSession = false
    private var expectedSession: String?
    private var requestedSession: String?

    enum DisconnectCause: String {
        case transport = "连接中断", timeout = "电脑响应超时", route = "网络切换"
        case network = "网络不可达", service = "连接被拒绝", pairing = "授权或身份不匹配"
        case permission = "本地网络权限关闭", confirmation = "操作确认超时"
        case stopped = "电脑停止共享", expired = "共享到期", discovery = "未发现在线电脑"
    }
    private(set) var connectionID: String?
    struct Incident: Identifiable {
        let connectionID: String?
        let id = UUID()
        let date = Date()
        let started = ContinuousClock.now
        let pin: String
        let cause: DisconnectCause
        var seconds: Double?
        var retries = 0
        var lastLatency: Int?
    }
    @Published private(set) var incidents: [Incident] = []
    struct ConnectionEvent: Identifiable {
        let connectionID: String?
        let id = UUID()
        let date = Date()
        let pin: String
        let detail: String
    }
    @Published private(set) var connectionEvents: [ConnectionEvent] = []
    private func trace(_ detail: String) {
        guard let pin = activePin else { return }
        connectionEvents.insert(ConnectionEvent(connectionID: connectionID, pin: pin, detail: detail), at: 0)
        connectionEvents = Array(connectionEvents.prefix(24))
    }
    // Only locally generated event descriptions and validated ephemeral IDs.
    var connectionReport: String {
        let events = connectionEvents.map { ($0.date, $0.connectionID, $0.detail) }
        let failures = incidents.map { item in
            let latency = item.lastLatency.map { " · \($0) ms" } ?? ""
            let recovery = item.seconds.map { String(format: " · %.1f s", $0) } ?? ""
            return (item.date, item.connectionID, item.cause.rawValue + " · 重试 \(item.retries)" + latency + recovery)
        }
        return (["Stellar Terminal · UTC"] + (events + failures).sorted { $0.0 > $1.0 }.map {
            $0.0.ISO8601Format() + "  " + ($0.1 ?? "-") + "  " + $0.2
        }).joined(separator: "\n")
    }

    func clearIncidents() {
        incidents.removeAll()
        connectionEvents.removeAll()
    }
    private func record(_ cause: DisconnectCause) {
        guard let pin = current?.pin ?? saved?.pin else { return }
        if attempts > 0, let last = incidents.first, last.pin == pin, last.seconds == nil { return }
        incidents.insert(Incident(connectionID: connectionID, pin: pin, cause: cause, lastLatency: latency), at: 0)
        incidents = Array(incidents.prefix(8))
    }
    private func recovered(on pin: String) {
        guard let index = incidents.firstIndex(where: { $0.pin == pin }), incidents[index].seconds == nil else { return }
        let elapsed = incidents[index].started.duration(to: .now).components
        incidents[index].seconds = Double(elapsed.seconds) + Double(elapsed.attoseconds) / 1e18
    }

    struct InputAction: Equatable {
        let take: Bool
        let revision: String
        let target: String
    }

    @Published private(set) var inputAction: InputAction?
    @Published private(set) var inputBusy = false

    enum InputState: String { case idle, mine, busy, available, released }
    @Published private(set) var inputState: InputState = .idle

    private func invalidateRetry() {
        guard returnRetry != nil else { return }
        returnRetry = nil
        if resendRequest?.returnTicket != nil { resendRequest = nil }
        error = "输入行或输入权已变化，已取消补回车。草稿已保留，请先核对终端。"
    }

    @Published private(set) var inputOwner = ""
    @Published private(set) var takeIn = 0
    @Published private(set) var resumeIn = 0

    private func updateInputState(_ reply: [String: Any]) {
        inputBusy = reply["inputBusy"] as? Bool == true
        inputOwner = String((reply["inputOwner"] as? String ?? "其他设备").prefix(60))
        takeIn = reply["takeIn"] as? Int ?? 0
        resumeIn = reply["resumeIn"] as? Int ?? 0
        if let action = reply["inputAction"] as? String, ["take", "release"].contains(action),
           let revision = reply["inputRevision"] as? String {
            inputAction = InputAction(take: action == "take", revision: revision, target: target)
        } else { inputAction = nil }
        let state = (reply["inputState"] as? String).flatMap(InputState.init(rawValue:))
        inputState = state ?? (inputBusy ? (inputAction == nil ? .busy : .available)
                                        : (inputAction == nil ? .idle : .mine))
        // Older desktops validate the ticket only when Return is sent.
        func stale(_ item: Submission) -> Bool {
            inputBusy || item.target != target || (state != nil && item.ticket != nil &&
                (state != .mine || reply["returnTicket"] as? String != item.ticket))
        }
        if let item = returnRetry, stale(item) { invalidateRetry() }
        if let item = awaitingSubmission, stale(item) {
            awaitingSubmission?.ticket = nil
            pendingReturn?.cancel()
        }
    }

    // Merely displaying a pane must never claim another device's input.
    var inputBlocked: Bool {
        inputBusy && !(inputAction?.take == true && inputAction?.target == target &&
                       inputAction?.revision.isEmpty == false)
    }
    private var handoff: (origin: MenuContext, action: InputAction, resume: (Link) -> Void)?

    private func claimInput(_ resume: @escaping (Link) -> Void) {
        guard inputBusy, !inputBlocked, control, let action = inputAction, !sending,
              !switching, frozen == nil, socket != nil else { return }
        handoff = (menuContext, action, resume)
        changeInput(action)
    }

    private func completeHandoff(_ accepted: Bool) {
        guard let request = handoff else { return }
        handoff = nil
        sending = false
        commandStarted = nil
        typingTarget = nil
        guard accepted, request.origin == menuContext, request.action == inputAction,
              frozen == nil, control, !switching, !missingSession, !waitingForTerminal else {
            keystrokes.removeAll()
            error = "输入状态已变化，未发送，请核对终端"
            return
        }
        inputBusy = false
        inputState = .mine
        inputAction = nil
        error = ""
        request.resume(self)
    }

    func changeInput(_ action: InputAction) {
        guard frozen == nil else { return }
        guard action == inputAction, action.target == target, action.take == inputBusy,
              let ws = socket, control, !sending, !switching else {
            error = "输入状态已变化，请重新核对终端"
            return
        }
        sending = true
        commandStarted = .now
        send(["inputAction": action.take ? "take" : "release", "revision": action.revision,
              "target": target], on: ws)
    }
    @Published private var remoteControl = false
    @Published var readOnly = UserDefaults.standard.bool(forKey: "phone.readOnly") {
        didSet {
            UserDefaults.standard.set(readOnly, forKey: "phone.readOnly")
            if readOnly {
                draftRevision &+= 1
                keystrokes.removeAll()
                pendingText?.interrupted = true
                pendingReturn?.cancel()
                resendRequest = nil
            }
        }
    }
    var hasInputPermission: Bool { remoteControl && !readOnly }
    var inputSuspended: Bool { suspension != nil }
    var control: Bool { hasInputPermission && !inputSuspended }
    @Published var controlPaused = false
    @Published var temporaryReadOnly = false
    @Published var connected = false
    @Published var autosaveDrafts = UserDefaults.standard.object(forKey: "autosaveDrafts") as? Bool ?? true {
        didSet {
            UserDefaults.standard.set(autosaveDrafts, forKey: "autosaveDrafts")
            if autosaveDrafts, !draft.isEmpty, let draftKey { saveDraft(draft, key: draftKey) }
            else if !autosaveDrafts {
                memoryOnly.merge(failedDrafts) { _, latest in latest }
                if let item = pendingDraft { memoryOnly[item.key] = (item.text, item.project, Date()) }
                cancelDraftWrite()
                failedDrafts.removeAll()
                draftRetry?.cancel()
                draftRetry = nil
                retrySeconds = 1
            }
        }
    }

    func resolveDraft(_ entry: SavedDraft, save: Bool) throws {
        let changes = memoryOnly.merging(failedDrafts) { _, latest in latest }
        guard entry.unsaved, let (key, item) = changes.first(where: {
            $0.key.computer == entry.computer && DraftStore.identifier($0.key) == entry.id
        }), item.date == entry.modified, item.text == entry.text, pendingDraft?.key != key,
              drafts[key] == entry.text else { throw CocoaError(.fileWriteFileExists) }
        if save {
            try DraftStore.write(item.text, key: key, project: item.project, uncertain: isUncertain(item.text, key), stage: stage(for: key, text: item.text)?.rawValue)
        } else {
            let previous = try storedDraft(key)
            drafts[key] = previous
            if draftKey == key {
                loadingDraft = true
                draft = previous
                loadingDraft = false
            }
        }
        excludeFromCleanup(key.computer, id: entry.id)
        memoryOnly[key] = nil
        failedDrafts[key] = nil
        if key == draftKey { draftWarning = "" }
    }

    func deleteDraft(_ saved: SavedDraft) throws {
        flushDraft()
        guard !memoryOnly.keys.contains(where: { DraftStore.identifier($0) == saved.id }),
              !failedDrafts.keys.contains(where: { DraftStore.identifier($0) == saved.id }) else {
            throw CocoaError(.fileWriteFileExists)
        }
        try DraftStore.delete(saved)
        excludeFromCleanup(saved.computer, id: saved.id)
        if let key = unconfirmed?.key, DraftStore.identifier(key) == saved.id { unconfirmed = nil }
        if let key = clearedDraft?.key, DraftStore.identifier(key) == saved.id { clearedDraft = nil }
        for key in drafts.keys.filter({ DraftStore.identifier($0) == saved.id && drafts[$0] == saved.text }) {
            drafts[key] = nil
        }
        if let draftKey, DraftStore.identifier(draftKey) == saved.id && draft == saved.text {
            loadingDraft = true
            draft = ""
            loadingDraft = false
        }
    }

    // Two identical strings can belong to different editing or connection
    // sessions. A pending confirmation must not apply to the newer one.
    private(set) var draftRevision = 0
    @Published var draft = "" {
        didSet {
            if !draft.utf8.elementsEqual(oldValue.utf8) {
                draftRevision &+= 1
                restoredDraftInfo = nil
                clearedDraft = nil
                returnRetry = nil
                resendRequest = nil
            }
            guard let draftKey, !loadingDraft else { return }
            saveDraft(draft, key: draftKey, deferWrite: !draft.isEmpty)
        }
    }
    @Published private(set) var restoredDraftInfo: String?
    private var draftDates: [DraftKey: Date] = [:]

    struct MenuContext: Equatable {
        let epoch: Int
        let pin, connection, session: String?
        let target: String
    }

    var menuContext: MenuContext {
        MenuContext(epoch: menuEpoch, pin: activePin, connection: connectionID,
                    session: panes.first { $0.id == target }?.session, target: target)
    }

    @Published private(set) var menuWarning = ""
    private var warningTimer: Task<Void, Never>?

    private func warnMenu(_ message: String) {
        warningTimer?.cancel()
        menuWarning = message
        warningTimer = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(3)) } catch { return }
            self?.menuWarning = ""
        }
    }

    func acceptsMenu(_ context: MenuContext, allowed: Bool = true) -> Bool {
        guard suspension == nil, connected, context == menuContext, !switching else {
            warnMenu("连接或终端已变化，请重新打开菜单")
            return false
        }
        guard allowed else {
            warnMenu("操作状态或权限已变化，请重新打开菜单")
            return false
        }
        return true
    }

    func acceptsPane(_ pane: Pane, from context: MenuContext) -> Bool {
        acceptsMenu(context, allowed: panes.contains { $0.id == pane.id && $0.session == pane.session })
    }

    var canUseMenuKey: Bool {
        control && !inputBlocked && !sending && frozen == nil && !missingSession &&
            !waitingForTerminal && panes.contains { $0.id == target && $0.state != "ended" }
    }

    struct ClearRequest {
        let revision: Int
        let key: DraftKey
        let text: String
    }
    var clearRequest: ClearRequest? {
        guard let draftKey, !draft.isEmpty else { return nil }
        return ClearRequest(revision: draftRevision, key: draftKey, text: draft)
    }
    func confirmDiscard(_ request: ClearRequest) {
        guard request.revision == draftRevision, request.key == draftKey, request.text == draft else {
            warnMenu("草稿已变化，未清除")
            return
        }
        discardCurrentDraft()
    }

    @Published private(set) var draftWarning = ""
    @Published private(set) var delivery = ""
    private var draftKey: DraftKey?
    enum InputProgram: String {
        case codex, claude, gemini, opencode, agy, shell, ssh, editor

        var prefersConversation: Bool {
            switch self {
            case .shell, .ssh, .editor: false
            default: true
            }
        }

        // Older hosts and wrappers may lack a foreground process hint.
        // Inspect only the live prompt and footer, never a title or scrollback.
        static func detect(_ hint: String?, screen: String, cursor: Int?) -> Self? {
            if let hint, let program = Self(rawValue: hint) { return program }
            let text = screen as NSString
            guard let cursor, (0...text.length).contains(cursor) else { return nil }
            let row = text.lineRange(for: NSRange(location: cursor, length: 0))
            let prompt = text.substring(with: row).trimmingCharacters(in: .whitespacesAndNewlines)
            let start = NSMaxRange(row)
            let footer = text.substring(with: NSRange(location: start, length: min(800, text.length - start)))
                .lowercased().split(separator: "\n", omittingEmptySubsequences: false).prefix(8).joined(separator: "\n")
            if prompt.hasPrefix("›") && (prompt.contains("Ask Codex") || footer.contains("for agents")
                || footer.contains("for shortcuts") || footer.contains("context left")
                || (footer.contains("gpt-") && footer.contains(" · "))) { return .codex }
            if prompt.hasPrefix("❯") || prompt.hasPrefix(">") {
                if footer.contains("shift+tab to cycle") || footer.contains("bypass permissions")
                    || (footer.contains("───") && footer.contains("? for shortcuts")) { return .claude }
                if prompt.contains("Type your message") && footer.contains("gemini-") { return .gemini }
            }
            return .shell
        }
    }

    @Published private(set) var inputProgram: InputProgram = .shell
    // Only deviations from the program default are stored, newest first.
    @Published private var inputOverrides: [String] = []
    private var temporaryOverrides: Set<String> = []
    private func modeID(_ key: DraftKey) -> String { Self.positionID(key) + "." + inputProgram.rawValue }

    var conversationInput: Bool {
        guard let key = draftKey else { return false }
        let id = modeID(key)
        let changed = key.persistent ? inputOverrides.contains(id) : temporaryOverrides.contains(id)
        return inputProgram.prefersConversation != changed
    }

    func setConversationInput(_ enabled: Bool, from origin: MenuContext) -> Bool {
        guard acceptsMenu(origin, allowed: composerContext != nil && !inputBlocked && frozen == nil),
              let key = composerDestination else { return false }
        let id = modeID(key)
        let changed = enabled != inputProgram.prefersConversation
        if key.persistent {
            var values = inputOverrides.filter { $0 != id }
            if changed { values.insert(id, at: 0) }
            inputOverrides = Array(values.prefix(256))
            UserDefaults.standard.set(inputOverrides, forKey: "phone.inputModes." + key.computer)
        } else {
            objectWillChange.send()
            if changed { temporaryOverrides.insert(id) }
            else { temporaryOverrides.remove(id) }
        }
        return true
    }

    var composerDestination: DraftKey? {
        connected && control && !waitingForTerminal && !switching && !sending ? draftKey : nil
    }
    private var loadingDraft = false
    private var deliveryTimer: Task<Void, Never>?
    private var awaitingReturn = false

    private func showDelivery(_ message: String, temporary: Bool = false) {
        deliveryTimer?.cancel()
        delivery = message
        if temporary {
            deliveryTimer = Task { [weak self] in
                try? await Task.sleep(for: .seconds(3))
                if !Task.isCancelled { self?.delivery = "" }
            }
        }
    }

    private var draftTimer: Task<Void, Never>?
    private var pendingDraft: (key: DraftKey, text: String, project: String)?

    private func cancelDraftWrite() {
        draftTimer?.cancel()
        draftTimer = nil
        pendingDraft = nil
    }

    private func saveDraft(_ text: String, key: DraftKey, deferWrite: Bool = false) {
        if cleanupFailures[key.computer] != nil { excludeFromCleanup(key.computer, id: DraftStore.identifier(key)) }
        drafts[key] = text
        draftDates[key] = text.isEmpty ? nil : Date()
        guard key.persistent else { return }
        if pendingDraft?.key != key { flushDraft() }
        cancelDraftWrite()
        let project = [panes.first { $0.id == target }?.project ?? "", selectedName]
            .filter { !$0.isEmpty }.joined(separator: " · ")
        if !autosaveDrafts {
            memoryOnly[key] = (text, project, Date())
            return
        }
        memoryOnly[key] = nil
        pendingDraft = (key, text, project)
        guard deferWrite else { flushDraft(); return }
        draftTimer = Task { [weak self] in
            do { try await Task.sleep(for: .milliseconds(300)) } catch { return }
            self?.flushDraft()
        }
    }

    // Keep failed writes scoped to their original computer and process, including
    // empty writes (a sent draft must not reappear after a failed deletion).
    private typealias DraftChange = (text: String, project: String, date: Date)
    @Published private var memoryOnly: [DraftKey: DraftChange] = [:]
    @Published private var failedDrafts: [DraftKey: DraftChange] = [:]
    private var draftRetry: Task<Void, Never>?
    private var retrySeconds = 1
    var unsavedCount: Int { failedDrafts.count }

    func visibleDrafts(_ stored: [SavedDraft], for pin: String) -> [SavedDraft] {
        var entries = stored.filter { $0.computer == pin }
        let changes = memoryOnly.merging(failedDrafts) { _, latest in latest }
        for (key, item) in changes where key.computer == pin {
            let id = DraftStore.identifier(key)
            entries.removeAll { $0.id == id }
            // A failed deletion must also mask the old disk copy.
            if !item.text.isEmpty {
                entries.append(SavedDraft(id: id, computer: pin, project: item.project,
                                          text: item.text, modified: item.date, unsaved: true, uncertain: isUncertain(item.text, key)))
            }
        }
        return entries.sorted { $0.modified > $1.modified }
    }

    private func persistDraft(_ key: DraftKey, text: String, project: String) {
        do {
            try DraftStore.write(text, key: key, project: project, uncertain: isUncertain(text, key), stage: stage(for: key, text: text)?.rawValue)
            failedDrafts[key] = nil
            if key == draftKey { draftWarning = "" }
        } catch {
            failedDrafts[key] = (text, project, Date())
        }
        if failedDrafts.isEmpty {
            draftRetry?.cancel()
            draftRetry = nil
            retrySeconds = 1
        } else if draftRetry == nil {
            let delay = retrySeconds
            retrySeconds = min(30, delay * 2)
            draftRetry = Task { [weak self] in
                do { try await Task.sleep(for: .seconds(delay)) } catch { return }
                self?.retryDrafts()
            }
        }
    }

    func retryDrafts() {
        draftRetry?.cancel()
        draftRetry = nil
        guard autosaveDrafts else { return }
        flushDraft()
        for (key, item) in failedDrafts {
            persistDraft(key, text: item.text, project: item.project)
        }
    }

    func flushDraft() {
        guard let item = pendingDraft else { return }
        cancelDraftWrite()
        persistDraft(item.key, text: item.text, project: item.project)
    }

    private func loadDraft(session: String?, target: String) {
        let key = DraftKey(computer: draftComputer, pane: session ?? target,
                           persistent: session != nil && computers.contains(where: { $0.pin == draftComputer }))
        guard draftKey != key else { return }
        draftRevision &+= 1
        flushDraft()
        clearedDraft = nil
        returnRetry = nil
        resendRequest = nil
        draftKey = key
        loadingDraft = true
        defer { loadingDraft = false }
        draftWarning = ""
        restoredDraftInfo = nil
        do {
            if let cached = drafts[key] { draft = cached }
            else { draft = key.persistent && autosaveDrafts ? try storedDraft(key) : "" }
            if !draft.isEmpty {
                let when = draftDates[key].map { " · " + $0.formatted(date: .abbreviated, time: .shortened) } ?? ""
                restoredDraftInfo = (memoryOnly[key] != nil || failedDrafts[key] != nil || !key.persistent ? "恢复未保存草稿" : "恢复草稿") + " · " + destinationLabel + when
            }
        } catch {
            draft = ""
            draftWarning = "无法读取本机草稿"
        }
    }

    // Empty set means the directory itself could not be listed. Never let
    // a retry of a previous clear remove a newly edited draft.
    @Published private(set) var cleanupFailures: [String: Set<String>] = [:]

    private func excludeFromCleanup(_ pin: String, id: String) {
        guard var ids = cleanupFailures[pin] else { return }
        ids.remove(id)
        cleanupFailures[pin] = ids.isEmpty ? nil : ids
    }

    private func discardDraftCache(for pin: String, only ids: Set<String>? = nil, keeping failed: Set<String> = []) {
        func removed(_ key: DraftKey) -> Bool {
            guard key.computer == pin else { return false }
            let id = DraftStore.identifier(key)
            return ids?.contains(id) != false && !failed.contains(id)
        }
        memoryOnly = memoryOnly.filter { !removed($0.key) }
        failedDrafts = failedDrafts.filter { !removed($0.key) }
        if let key = pendingDraft?.key, removed(key) { cancelDraftWrite() }
        if let key = unconfirmed?.key, removed(key) { unconfirmed = nil }
        if let key = clearedDraft?.key, removed(key) { clearedDraft = nil }
        draftDates = draftDates.filter { !removed($0.key) }
        drafts = drafts.filter { !removed($0.key) }
        if let draftKey, removed(draftKey) {
            loadingDraft = true
            draft = ""
            loadingDraft = false
        }
    }

    func confirmClear(_ record: Invite, retry: Bool = false) {
        guard matchesSelection(record) else { return }
        let pin = record.pin
        if retry && cleanupFailures[pin] == nil { return }
        let ids = retry ? cleanupFailures[pin] : nil
        clearDrafts(for: pin, only: ids?.isEmpty == true ? nil : ids)
    }

    private func clearDrafts(for pin: String, only ids: Set<String>? = nil) {
        do {
            let failed = try DraftStore.clear(pin, only: ids)
            discardDraftCache(for: pin, only: ids, keeping: failed)
            cleanupFailures[pin] = failed.isEmpty ? nil : failed
            if draftComputer == pin { draftWarning = "" }
        } catch {
            cleanupFailures[pin] = ids ?? []
        }
    }
    @Published var projects: [Project] = []
    @Published private(set) var codexProfiles: [CodexProfile] = []

    var lastCodexProfile: CodexProfile? {
        guard let pin = activePin, let id = UserDefaults.standard.string(forKey: "phone.codex." + pin) else { return nil }
        return codexProfiles.first { $0.id == id }
    }

    private func recordCodexLaunch(_ reply: [String: Any]) {
        guard reply["accepted"] as? Bool == true, reply["created"] is String,
              let pin = activePin, let id = reply["codexProfile"] as? String,
              id.isEmpty || codexProfiles.contains(where: { $0.id == id }) else { return }
        UserDefaults.standard.set(id, forKey: "phone.codex." + pin)
    }

    func updateCodexProfiles(_ rows: [[String: Any]]) {
        let profiles = rows.compactMap { row -> CodexProfile? in
            guard let id = row["id"] as? String, !id.isEmpty, let port = row["port"] as? String,
                  let full = row["full"] as? Bool else { return nil }
            return CodexProfile(id: id, port: port, full: full)
        }
        if profiles != codexProfiles { codexProfiles = profiles }
    }

    @Published private(set) var sharedWindows: [SharedWindow] = []

    func updateWindows(_ rows: [[String: String]]) {
        var ids = Set<String>()
        let windows = rows.enumerated().compactMap { index, row -> SharedWindow? in
            guard let id = row["id"], !id.isEmpty, ids.insert(id).inserted,
                  let name = row["name"], !name.isEmpty else { return nil }
            return SharedWindow(id: id, name: name, project: row["project"] ?? "", number: index + 1)
        }
        if windows != sharedWindows { sharedWindows = windows }
    }
    @Published private(set) var backgroundSessions: [Project] = []
    @Published private(set) var backgroundInfo: [String: [String: String]] = [:]
    struct BackgroundPreview: Identifiable {
        let id: String
        let text: String
    }
    @Published var backgroundPreview: BackgroundPreview?

    func updateBackground(_ rows: [[String: String]]) {
        var info: [String: [String: String]] = [:]
        let sessions: [Project] = rows.compactMap { row in
            guard let id = row["id"], let name = row["name"], info[id] == nil else { return nil }
            info[id] = row
            return Project(id: id, name: name)
        }
        if let preview = backgroundPreview, info[preview.id] == nil { backgroundPreview = nil }
        if backgroundInfo != info { backgroundInfo = info }
        if backgroundSessions != sessions { backgroundSessions = sessions }
    }

    func allowsBackground(_ action: String, _ id: String) -> Bool {
        guard let row = backgroundInfo[id] else { return false }
        if action != "preview" && (readOnly || (!control && !waitingForTerminal)) { return false }
        if action == "extend" && !id.hasPrefix("timed-") { return false }
        if let rights = row["rights"] {
            return rights.split(separator: ",").contains(Substring(action))
        }
        return action == "preview" ? row["preview"] == "1" : ["attach", "extend", "end"].contains(action)
    }

    func backgroundDetails(_ id: String) -> String {
        guard let row = backgroundInfo[id] else { return "" }
        var parts: [String] = []
        if let ts = Double(row["expires"] ?? ""), ts.isFinite {
            let minutes = min(999999, max(0, ceil((ts - Date().timeIntervalSince1970) / 60)))
            parts.append(ts == 0 ? "手动结束" : "剩余 \(Int(minutes) / 60)h \(Int(minutes) % 60)m")
        }
        if let cpu = Int(row["cpu"] ?? "") { parts.append("CPU \(cpu)%") }
        if let mb = Int(row["memory"] ?? "") { parts.append("\(mb) MiB") }
        return parts.joined(separator: " · ")
    }
    @Published private var favorites: Set<String> = []

    var orderedProjects: [Project] {
        projects.filter(isFavorite) + projects.filter { !isFavorite($0) }
    }

    private func projectKey(_ project: Project) -> String {
        Data(SHA256.hash(data: Data(project.name.utf8))).base64EncodedString()
    }

    func isFavorite(_ project: Project) -> Bool {
        favorites.contains(projectKey(project))
    }

    func toggleFavorite(_ project: Project) {
        guard let pin = current?.pin, projects.contains(where: { $0.id == project.id }) else { return }
        let key = projectKey(project)
        if !favorites.insert(key).inserted { favorites.remove(key) }
        if computers.contains(where: { $0.pin == pin }) {
            UserDefaults.standard.set(Array(favorites), forKey: "favoriteProjects." + pin)
        }
    }

    @Published var panes: [Pane] = []
    @Published private var pinnedPanes: [String] = []

    @Published private var recentSessions: [String] = []
    @Published private var aliases: [String: String] = [:]

    var previousPane: Pane? {
        for session in recentSessions {
            if let pane = panes.first(where: { $0.session == session && $0.id != target }) { return pane }
        }
        return nil
    }

    var recentPanes: [Pane] {
        recentSessions.compactMap { session in
            panes.first { $0.session == session && $0.id != target }
        }
    }

    private func rememberPane(_ session: String, on pin: String?) {
        guard recentSessions.first != session else { return }
        recentSessions = [session] + recentSessions.filter { $0 != session }.prefix(8)
        if let pin { UserDefaults.standard.set(recentSessions, forKey: "recentSessions." + pin) }
    }

    func alias(_ pane: Pane) -> String { aliases[pane.session] ?? "" }

    func rename(_ pane: Pane, to value: String) {
        guard let pin = current?.pin, panes.contains(where: { $0.id == pane.id && $0.session == pane.session }) else { return }
        let name = String(value.trimmingCharacters(in: .whitespacesAndNewlines).prefix(60))
        aliases[pane.session] = name.isEmpty ? nil : name
        if computers.contains(where: { $0.pin == pin }) {
            UserDefaults.standard.set(aliases, forKey: "paneAliases." + pin)
        }
    }

    var destinationLabel: String {
        let project = panes.first { $0.id == target }?.project ?? ""
        return [activeName ?? connectionHost ?? "电脑", project, selectedName].filter { !$0.isEmpty }.joined(separator: " › ")
    }

    // Resolve collisions in desktop order before filtering or grouping the list.
    struct PaneTitles {
        private var counts: [String: Int] = [:]
        private var positions: [String: Int] = [:]
        private var names: [String: Int] = [:]
        private var windowCounts: [String: Int] = [:]
        private var projectWindows: [String: Set<String>] = [:]
        let windowRows: [String: String]
        fileprivate let picker: [String: String]
        fileprivate let details: [String: String]
        private let compact: [String: String]
        private let aliases: [String: String]

        // Reserve literal names before numbering duplicates, including names like "Solo #1".
        static func uniqueTitles(_ entries: [(String, String)]) -> [String: String] {
            var totals: [String: Int] = [:]
            for (_, title) in entries { totals[title, default: 0] += 1 }
            var positions: [String: Int] = [:]
            var result: [String: String] = [:]
            for (id, title) in entries {
                var candidate = title
                if totals[title, default: 0] > 1 {
                    repeat {
                        positions[title, default: 0] += 1
                        candidate = title + " #" + String(positions[title, default: 0])
                    } while totals[candidate] != nil
                }
                result[id] = candidate
            }
            return result
        }

        init(_ panes: [Pane], aliases: [String: String]) {
            self.aliases = aliases
            var originals: [(String, String)] = []
            var configurations: [String: String] = [:]
            var windows: [String: [(String, String)]] = [:]
            var childNames: [String: String] = [:]
            for pane in panes {
                let parts = pane.listParts
                originals.append((pane.id, aliases[pane.session] ?? parts.name))
                configurations[pane.id] = parts.detail
                windows[pane.windowID, default: []].append((pane.id, aliases[pane.session] ?? parts.short))
                if !pane.windowID.isEmpty {
                    // Only shorten generated tab names, never a user alias or split label.
                    if aliases[pane.session] == nil, !pane.project.isEmpty {
                        for kind in ["Shell", "Codex"] where parts.short == pane.project + " · " + kind &&
                            pane.name == pane.window + " · " + parts.short + " · 1" {
                            childNames[pane.id] = kind
                        }
                    }
                    windowCounts[pane.windowID, default: 0] += 1
                    projectWindows[pane.project, default: []].insert(pane.windowID)
                }
            }
            var children: [String: String] = [:]
            var numbered: [String: String] = [:]
            for (windowID, entries) in windows {
                if !windowID.isEmpty && entries.count > 1 {
                    let labels = entries.map { id, title in (id, childNames[id] ?? title) }
                    children.merge(Self.uniqueTitles(labels)) { first, _ in first }
                }
                numbered.merge(Self.uniqueTitles(entries)) { first, _ in first }
            }
            windowRows = children
            picker = numbered
            details = configurations
            compact = Self.uniqueTitles(originals)
            for pane in panes {
                let title = aliases[pane.session] ?? pane.name
                counts[title, default: 0] += 1
                positions[pane.id] = counts[title]
                names[pane.name, default: 0] += 1
            }
        }

        func isMultiWindow(_ id: String) -> Bool { (windowCounts[id] ?? 0) > 1 }

        func isWindow(_ group: PaneGroup) -> Bool {
            windowCounts[group.id] != nil && group.panes.first?.windowID == group.id
        }

        func row(_ pane: Pane, projectFirst: Bool, group: String, window: SharedWindow? = nil,
                 single: Bool = false) -> (title: String, subtitle: String) {
            let name = picker[pane.id] ?? listTitle(pane)
            var project = pane.project.isEmpty ? (window?.name ?? pane.window) : pane.project
            if single && !group.isEmpty {
                project = group
            } else if projectFirst, let window, (projectWindows[pane.project]?.count ?? 0) > 1 {
                project = "\(window.number). " + project
            }
            if projectFirst && !project.isEmpty && project != name && aliases[pane.session] == nil {
                let proxy = details[pane.id]?.components(separatedBy: " · ").first { $0.hasPrefix("代理") }
                return (project, single ? [name, proxy].compactMap { $0 }.joined(separator: " · ") : name)
            }
            let grouped = group == project || group.hasPrefix(project + " #")
            let context = project != name && (projectFirst || !grouped) ? project : ""
            let detail = aliases[pane.session] == nil ? details[pane.id] : (context.isEmpty ? pane.listParts.short : nil)
            let subtitle = [context, detail ?? ""].filter { !$0.isEmpty && $0 != name }.joined(separator: " · ")
            return (name, subtitle)
        }

        func listTitle(_ pane: Pane) -> String {
            compact[pane.id] ?? aliases[pane.session] ?? pane.listName
        }

        func title(_ pane: Pane) -> String {
            let title = aliases[pane.session] ?? pane.name
            guard counts[title, default: 0] > 1, let number = positions[pane.id] else { return title }
            return title + " #\(number)"
        }

        func needsContext(_ pane: Pane) -> Bool { names[pane.name, default: 0] > 1 }
    }

    var paneTitles: PaneTitles { PaneTitles(panes, aliases: aliases) }

    func paneTitle(_ pane: Pane) -> String {
        let title = aliases[pane.session] ?? pane.name
        let matches = panes.filter { (aliases[$0.session] ?? $0.name) == title }
        guard matches.count > 1, let index = matches.firstIndex(where: { $0.session == pane.session }) else { return title }
        return title + " #\(index + 1)"
    }

    func paneLabel(_ pane: Pane) -> String {
        return [pane.project, paneTitle(pane)].filter { !$0.isEmpty }.joined(separator: " › ")
    }

    func pinned(_ pane: Pane) -> Bool { pinnedPanes.contains(pane.session) }

    func togglePin(_ pane: Pane) {
        guard let pin = current?.pin, panes.contains(where: { $0.id == pane.id && $0.session == pane.session }) else { return }
        if pinned(pane) {
            pinnedPanes.removeAll { $0 == pane.session }
        } else {
            pinnedPanes.insert(pane.session, at: 0)
            pinnedPanes = Array(pinnedPanes.prefix(128))
        }
        if computers.contains(where: { $0.pin == pin }) {
            UserDefaults.standard.set(pinnedPanes, forKey: "pinnedPanes." + pin)
        }
    }

    struct ProjectLink: Codable, Identifiable, Equatable {
        let pin: String
        let project: String
        let name: String
        var id: String { pin + "." + project }
    }
    @Published private(set) var projectLinks: [ProjectLink] = {
        guard let data = UserDefaults.standard.data(forKey: "phone.projectLinks") else { return [] }
        return (try? JSONDecoder().decode([ProjectLink].self, from: data)) ?? []
    }() {
        didSet { UserDefaults.standard.set(try? JSONEncoder().encode(projectLinks), forKey: "phone.projectLinks") }
    }
    @Published private(set) var projectFilter: ProjectLink?
    private var pendingProject: ProjectLink?

    func shortcut(for pane: Pane) -> ProjectLink? {
        guard let pin = current?.pin, !pane.project.isEmpty, !pane.projectID.isEmpty,
              computers.contains(where: { $0.pin == pin }) else { return nil }
        return ProjectLink(pin: pin, project: pane.projectID, name: pane.project)
    }

    func toggleShortcut(_ shortcut: ProjectLink) {
        if projectLinks.contains(where: { $0.id == shortcut.id }) {
            projectLinks.removeAll { $0.id == shortcut.id }
        } else if panes.contains(where: { self.shortcut(for: $0) == shortcut }) {
            projectLinks.insert(shortcut, at: 0)
            projectLinks = Array(projectLinks.prefix(64))
        }
    }

    func openProject(_ shortcut: ProjectLink) {
        guard !sending, !switching, projectLinks.contains(shortcut),
              computers.contains(where: { $0.pin == shortcut.pin }) else { return }
        if current?.pin == shortcut.pin && screen != nil { projectFilter = shortcut }
        else {
            switchComputer(shortcut.pin)
            if saved?.pin == shortcut.pin { pendingProject = shortcut }
        }
    }

    func clearProjectFilter() { projectFilter = nil }

    struct DesktopPreset: Identifiable, Equatable {
        let id, scope, title, text: String
    }

    struct PresetCatalog: Equatable {
        let origin: MenuContext
        let project, blocker, version: String
        let items: [DesktopPreset]
        let omitted: Int
    }

    @Published private(set) var presetAccess: Bool?
    @Published private(set) var presetCatalog: PresetCatalog?
    @Published private(set) var presetError = ""
    private var presetRequest: (ticket: String, origin: MenuContext)?
    private var presetTimeout: Task<Void, Never>?

    func clearPresets() {
        presetTimeout?.cancel()
        presetTimeout = nil
        presetRequest = nil
        if presetCatalog != nil { presetCatalog = nil }
        if !presetError.isEmpty { presetError = "" }
    }

    func fetchPresets() {
        guard presetRequest == nil, presetAccess == true, let origin = composerContext?.menu,
              let session = origin.session, let ws = socket else { return }
        let ticket = UUID().uuidString
        presetRequest = (ticket, origin)
        var message = ["presetList": ticket, "target": origin.target, "session": session]
        if let current = presetCatalog, current.origin == origin { message["version"] = current.version }
        send(message, on: ws)
        presetTimeout = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(8)) } catch { return }
            guard let self, self.presetRequest?.ticket == ticket else { return }
            self.clearPresets()
            self.presetError = "读取超时，正在重试"
        }
    }

    private func receivePresets(_ reply: [String: Any], ticket: String) {
        guard let request = presetRequest, request.ticket == ticket else { return }
        presetTimeout?.cancel()
        presetRequest = nil
        guard presetAccess == true, request.origin == composerContext?.menu else { clearPresets(); return }
        let version = reply["version"] as? String ?? ""
        let items: [DesktopPreset]
        if let current = presetCatalog, current.origin == request.origin, !version.isEmpty, current.version == version {
            items = current.items
        } else if let rows = reply["items"] as? [[String: String]] {
            var ids = Set<String>()
            items = rows.compactMap { row -> DesktopPreset? in
                guard let id = row["id"], ids.insert(id).inserted, let scope = row["scope"],
                      ["global", "project"].contains(scope), let title = row["title"], let text = row["text"] else { return nil }
                return DesktopPreset(id: id, scope: scope, title: title, text: text)
            }
        } else {
            clearPresets()
            presetError = reply["reason"] as? String ?? "无法读取快捷命令"
            return
        }
        let catalog = PresetCatalog(origin: request.origin, project: reply["project"] as? String ?? "",
                                    blocker: reply["blocker"] as? String ?? "请更新电脑端",
                                    version: version, items: items, omitted: reply["omitted"] as? Int ?? 0)
        if presetCatalog != catalog { presetCatalog = catalog }
        if !presetError.isEmpty { presetError = "" }
    }

    func currentPreset(_ item: DesktopPreset) -> Bool {
        guard let catalog = presetCatalog else { return false }
        return presetAccess == true && catalog.origin == composerContext?.menu && catalog.items.contains(item)
    }

    var presetBlocker: String {
        if inputProgram != .shell { return "请切换到空闲的本地 Shell 后执行" }
        if !canUseMenuKey || inputBusy || !keystrokes.isEmpty || returnRetry != nil { return "请先处理终端输入或返回实时画面" }
        return presetCatalog?.blocker ?? "等待读取快捷命令"
    }

    func runPreset(_ item: DesktopPreset) -> Bool {
        guard currentPreset(item), presetBlocker.isEmpty, let session = menuContext.session,
              let ws = socket else { return false }
        commandStarted = .now
        sending = true
        send(["runPreset": item.id, "target": target, "session": session], on: ws)
        return true
    }

    struct PanePeek {
        let ticket = UUID().uuidString
        let pane: Pane
        let origin: MenuContext
        var caption: String
        var text: String
    }
    @Published private(set) var peek: PanePeek?
    private var supportsPeek = false
    private var peekTimeout: Task<Void, Never>?

    func endPeek() {
        peekTimeout?.cancel()
        peekTimeout = nil
        if peek != nil { peek = nil }
    }

    func beginPeek(_ pane: Pane) {
        endPeek()
        guard connected, suspension == nil, !switching,
              panes.contains(where: { $0.id == pane.id && $0.session == pane.session }) else { return }
        var card = PanePeek(pane: pane, origin: menuContext, caption: "正在读取画面…", text: "")
        if pane.id == target && !missingSession {
            card.caption = "当前画面"
            card.text = String((latestScreen ?? "").suffix(8192))
            peek = card
        } else if supportsPeek, let ws = socket {
            peek = card
            let ticket = card.ticket
            send(["peek": ticket, "target": pane.id, "session": pane.session], on: ws)
            peekTimeout = Task { [weak self] in
                do { try await Task.sleep(for: .seconds(3)) } catch { return }
                self?.finishPeek(ticket, nil)
            }
        } else {
            let cached = visitedScreens[pane.session]
            card.caption = cached == nil ? "电脑端暂不支持预览，轻点进入" : "上次查看 · 非实时"
            card.text = String((cached ?? "").suffix(8192))
            peek = card
        }
    }

    private func finishPeek(_ ticket: String, _ snapshot: String?) {
        guard var card = peek, card.ticket == ticket, peekTimeout != nil else { return }
        peekTimeout?.cancel()
        peekTimeout = nil
        guard connected, suspension == nil, !switching, card.origin == menuContext,
              panes.contains(where: { $0.id == card.pane.id && $0.session == card.pane.session }) else {
            endPeek()
            return
        }
        card.caption = snapshot == nil ? "暂时无法预览，请重试" : "按下时的画面"
        card.text = String((snapshot ?? "").suffix(8192))
        peek = card
    }

    // Keep only the last visible output of visited sessions on this connection.
    private var visitedScreens: [String: String] = [:]
    private var visitedOrder: [String] = []
    private func rememberScreen() {
        guard let pane = panes.first(where: { $0.id == target }), !missingSession,
              let text = latestScreen, !text.isEmpty else { return }
        visitedScreens[pane.session] = text
        visitedOrder.removeAll { $0 == pane.session }
        visitedOrder.append(pane.session)
        var bytes = visitedScreens.values.reduce(0) { $0 + $1.utf8.count }
        while bytes > 8 * 1024 * 1024 || visitedOrder.count > 64 {
            bytes -= visitedScreens.removeValue(forKey: visitedOrder.removeFirst())?.utf8.count ?? 0
        }
    }

    func outputMatch(_ pane: Pane, query: String) -> String? {
        guard !query.isEmpty, screen != nil else { return nil }
        let output = pane.id == target && !missingSession ? latestScreen : visitedScreens[pane.session]
        guard let output, let range = output.localizedStandardRange(of: query) else { return nil }
        let start = output.index(range.lowerBound, offsetBy: -24, limitedBy: output.startIndex) ?? output.startIndex
        return String(output[start...].prefix(96)).replacingOccurrences(of: "\n", with: " ")
    }

    func matchingPanes(_ query: String, titles: PaneTitles? = nil,
                       groupTitle: (Pane) -> String = { _ in "" }) -> [Pane] {
        let text = query.trimmingCharacters(in: .whitespacesAndNewlines)
        let display = text.isEmpty ? nil : (titles ?? paneTitles)
        let matches = panes.filter { pane in
            if let projectFilter, projectFilter.pin != current?.pin || pane.projectID != projectFilter.project { return false }
            return text.isEmpty || pane.name.localizedStandardContains(text) ||
                pane.project.localizedStandardContains(text) || pane.window.localizedStandardContains(text) ||
                groupTitle(pane).localizedStandardContains(text) ||
                display?.listTitle(pane).localizedStandardContains(text) == true ||
                display?.picker[pane.id]?.localizedStandardContains(text) == true ||
                display?.windowRows[pane.id]?.localizedStandardContains(text) == true ||
                display?.details[pane.id]?.localizedStandardContains(text) == true ||
                pane.listName.localizedStandardContains(text) || outputMatch(pane, query: text) != nil
        }
        let favorites = pinnedPanes.compactMap { session in matches.first { $0.session == session } }
        return favorites + matches.filter { !pinned($0) }
    }

    enum PaneFilter: String, CaseIterable {
        case all = "全部状态", waiting = "待操作", running = "运行中", failed = "失败", idle = "空闲"
        func includes(_ state: String) -> Bool {
            switch self {
            case .all: true
            case .waiting: state == "waiting"
            case .running: ["running", "submitted", "output"].contains(state)
            case .failed: state == "failed"
            case .idle: ["idle", "done", "ended"].contains(state)
            }
        }
    }

    @Published private var folded = Set(UserDefaults.standard.stringArray(forKey: "phone.folded") ?? [])
    func foldedGroup(_ id: String, mode: String) -> Bool {
        folded.contains((activePin ?? "") + "." + mode + "." + id)
    }
    func toggleGroup(_ id: String, mode: String) {
        guard let pin = activePin, computers.contains(where: { $0.pin == pin }) else { return }
        let key = pin + "." + mode + "." + id
        if !folded.insert(key).inserted { folded.remove(key) }
        UserDefaults.standard.set(Array(folded), forKey: "phone.folded")
    }

    func paneGroups(_ query: String, by mode: String, filter: PaneFilter = .all,
                    titles: PaneTitles? = nil) -> [PaneGroup] {
        func groupKey(_ pane: Pane) -> (String, String) {
            if mode == "project" { return (pane.projectID, pane.project.isEmpty ? "未指定项目" : pane.project) }
            if mode == "window" && !pane.windowID.isEmpty {
                return (pane.windowID, pane.window.isEmpty ? "窗口" : pane.window)
            }
            return ("all", "共享终端")
        }

        // Resolve window labels before filtering so a search or pin cannot rename a group.
        var keys: [(String, String)] = []
        var projects: [String: String] = [:]
        var multiple = Set<String>()
        for pane in panes {
            let (id, title) = groupKey(pane)
            if let project = projects[id] {
                multiple.insert(id)
                if project != pane.project { projects[id] = "" }
            } else {
                keys.append((id, title))
                projects[id] = pane.project
            }
        }
        let windows = mode == "window" ? Dictionary(uniqueKeysWithValues: sharedWindows.map { ($0.id, $0) }) : [:]
        if !windows.isEmpty {
            keys.sort { (windows[$0.0]?.number ?? Int.max) < (windows[$1.0]?.number ?? Int.max) }
        }
        let labels = PaneTitles.uniqueTitles(keys.map { id, title in
            if mode == "window", id != "all", !multiple.contains(id), let project = projects[id], !project.isEmpty {
                return (id, project)
            }
            if let window = windows[id] { return (id, window.name) }
            guard mode == "window", let project = projects[id], !project.isEmpty,
                  title.hasSuffix("-" + project) || title.contains("-" + project + " - ") else {
                return (id, title)
            }
            return (id, project)
        })
        var groups: [PaneGroup] = []
        var indices: [String: Int] = [:]
        let matches = matchingPanes(query, titles: titles) { pane in
            [labels[groupKey(pane).0], windows[pane.windowID]?.title].compactMap { $0 }.joined(separator: " ")
        }
        for pane in matches where filter.includes(pane.state) {
            let id = pinned(pane) ? "favorites" : groupKey(pane).0
            if let i = indices[id] { groups[i].panes.append(pane) }
            else {
                indices[id] = groups.count
                groups.append(PaneGroup(id: id, title: labels[id] ?? "收藏", panes: [pane]))
            }
        }
        guard !windows.isEmpty else { return groups }
        let ordered = ["favorites"] + keys.map { $0.0 }
        return ordered.compactMap { id in indices[id].map { groups[$0] } }
    }

    @Published var events: [PhoneEvent] = []
    @Published var notice: PhoneEvent?
    @Published var notifications = UserDefaults.standard.bool(forKey: "localNotifications")

    func toggleNotifications() async {
        if notifications {
            notifications = false
        } else {
            let granted = try? await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound])
            notifications = granted == true
            if !notifications { error = "请在系统设置中允许通知" }
        }
        UserDefaults.standard.set(notifications, forKey: "localNotifications")
        scheduleExpiryReminder()
    }

    private func updateEvents(_ rows: [[String: String]]) {
        let items = rows.compactMap(PhoneEvent.init)
        if events != items { events = items }
        // A pause is history only. A prompt can also be resolved while offline.
        let active = items.filter { event in
            event.kind == "alert" || (event.kind == "waiting" &&
                panes.contains { $0.id == event.target && $0.state == "waiting" })
        }
        if let notice, !active.contains(where: { $0.id == notice.id }) { self.notice = nil }
        guard let latest = items.last else { return }
        let defaults = UserDefaults.standard
        let eventKey = "lastTerminalEvent." + (current?.pin ?? "")
        let previous = defaults.string(forKey: eventKey)
        guard previous != latest.id else { return }
        defaults.set(latest.id, forKey: eventKey)
        let newItems = items.reversed().prefix { $0.id != previous }
        guard let recent = active.last(where: { event in newItems.contains { $0.id == event.id } }),
              abs(recent.date.timeIntervalSinceNow) < 15 else { return }
        notice = recent
        guard notifications else { return }
        let content = UNMutableNotificationContent()
        content.title = "Stellar Terminal"
        content.body = recent.title
        content.sound = .default
        let request = UNNotificationRequest(identifier: recent.id, content: content, trigger: nil)
        UNUserNotificationCenter.current().add(request, withCompletionHandler: nil)
    }

    @Published var target = ""
    @Published var switching = false
    private var drafts: [DraftKey: String] = [:]
    private var requested: String?
    private var commandStarted: ContinuousClock.Instant?
    var compactSelectedName: String {
        guard !waitingForTerminal, let pane = panes.first(where: { $0.id == target }) else { return selectedName }
        let siblings = panes.filter { $0.windowID == pane.windowID }
        let name: String
        if siblings.count > 1 {
            let titles = PaneTitles(siblings, aliases: aliases)
            name = titles.windowRows[pane.id] ?? titles.picker[pane.id] ?? pane.listParts.short
        } else {
            name = aliases[pane.session] ?? pane.listParts.short
        }
        let project = pane.project.isEmpty ? pane.window : pane.project
        if project.isEmpty || name == project || name.hasPrefix(project + " · ") { return name }
        return project + " · " + name
    }

    var selectedName: String {
        if waitingForTerminal { return panes.isEmpty ? "等待终端启动" : "选择共享终端" }
        guard let pane = panes.first(where: { $0.id == target }) else { return "当前终端" }
        return paneTitle(pane)
    }

    func create(_ kind: String, project: String, window: SharedWindow? = nil, profile: CodexProfile? = nil) -> Bool {
        if let profile, kind != "codex" || !codexProfiles.contains(profile) {
            warnMenu("Codex 预设或授权已变化，请重新选择")
            return false
        }
        let background = ["attach", "extend", "end", "preview"].contains(kind)
        guard frozen == nil, (background && allowsBackground(kind, project)) || kind == "shell" || kind == "codex" else { return false }
        let canSend = kind == "preview" || (!readOnly && (control || waitingForTerminal))
        guard suspension == nil, canSend, let ws = socket, !sending, !switching, !target.isEmpty,
              window.map({ !background && $0.project == project && sharedWindows.contains($0) }) ?? true,
              (background ? backgroundSessions : projects).contains(where: { $0.id == project }) else {
            warnMenu("当前无法启动，请检查连接和项目权限")
            return false
        }
        commandStarted = .now
        sending = true
        var message: [String: Any] = ["launch": kind, "project": project, "target": target]
        if let profile {
            message["codexProfile"] = profile.id
            if profile.full { message["confirmFull"] = true }
        }
        if let window { message["window"] = window.id }
        send(message, on: ws)
        return true
    }

    @Published private(set) var canLocate = false

    private var locateAfterSelection: Pane?

    func choose(_ pane: Pane, locateOnDesktop: Bool = false) {
        guard suspension == nil, socket != nil, !sending, !switching,
              panes.contains(where: { $0.id == pane.id && $0.session == pane.session }) else { return }
        if locateOnDesktop {
            guard control, canLocate else { return }
            if target == pane.id { locate(); return }
            locateAfterSelection = pane
        }
        select(pane.id)
    }

    func locate() {
        guard let ws = socket, canLocate, control, !sending, !switching, !target.isEmpty else { return }
        commandStarted = .now
        sending = true
        send(["locate": target], on: ws)
    }

    func select(_ id: String) {
        guard suspension == nil, let ws = socket, !sending, !switching, target != id || missingSession else { return }
        flushDraft()
        endPeek()
        requested = id
        requestedSession = panes.first { $0.id == id }?.session
        commandStarted = .now
        switching = true
        send(["select": id], on: ws)
    }

    @Published var sending = false
    @Published var acceptsPhotos = false
    @Published var sentImage = false
    private var sendingImage = false
    private var supportsReceipts = false
    @Published private(set) var pauseAfterPhoto = false
    var uploadingPhotos: Bool { sendingImage && photoKey != nil }
    private var cancelAfterPhoto = false
    func pausePhotos(cancelRemaining: Bool = false) {
        guard uploadingPhotos else { return }
        cancelAfterPhoto = cancelRemaining
        pauseAfterPhoto = true
    }
    struct PasteItem: Identifiable {
        let created = Date()
        let id = UUID()
        let title: String
        let text: String
    }
    struct PhotoBatch: Identifiable {
        let created = Date()
        let tokens = (0..<6).map { _ in UUID() }
        var bytes: Int { remaining.reduce(0) { $0 + $1.count } }
        let id = UUID()
        let title: String
        let total: Int
        var remaining: [Data]
        var completed: Int { total - remaining.count }
    }
    @Published private(set) var pastes: [DraftKey: PasteItem] = [:]
    @Published private(set) var batches: [DraftKey: PhotoBatch] = [:]
    // Confirmed JPEGs only. Never infer a file path or attachment identity
    // from text printed by a terminal, including reusable image numbers.
    struct PastedPhoto: Identifiable {
        let id: UUID
        let key: DraftKey
        let data: Data
        var inComposer = true
        var visible = false
    }
    var inlinePhotos: [PastedPhoto] { pastedPhotos.filter { $0.inComposer && $0.visible } }

    // A paste receipt often precedes the screen echo. Only bind confirmed
    // images as their markers appear. Keep unpainted receipts for later frames.
    private func reconcilePhotos() {
        guard !photoHistory.isEmpty, let screen, let cursor, !remoteScrolling,
              let markers = TerminalSurface.Surface.composerMarkers(in: screen, cursor: cursor) else { return }
        let current = pastedPhotos.filter(\.inComposer)
        guard !current.isEmpty else { return }
        let shown = current.filter(\.visible)
        let count = markers.ranges.count
        guard count != shown.count, count <= current.count else { return }
        var history = photoHistory
        if count < shown.count {
            // After an attachment edit the caret is at the cut, before the
            // renumbered suffix. Retire exactly the deleted span.
            let start = markers.ranges.prefix { NSMaxRange($0) <= cursor }.count
            let removed = Set(shown[start..<(start + shown.count - count)].map(\.id))
            for i in history.indices where removed.contains(history[i].id) { history[i].inComposer = false }
        } else {
            let ids = Set(current.prefix(count).map(\.id))
            for i in history.indices where ids.contains(history[i].id) { history[i].visible = true }
        }
        photoHistory = history
    }

    private func finishPhotoInput() {
        guard let draftKey, photoHistory.contains(where: { $0.key == draftKey && $0.inComposer }) else { return }
        photoHistory = photoHistory.map { item in
            var photo = item
            if photo.key == draftKey { photo.inComposer = false }
            return photo
        }
    }

    @Published private var photoHistory: [PastedPhoto] = []
    var pastedPhotos: [PastedPhoto] {
        guard connected, !missingSession, !switching, let draftKey,
              panes.contains(where: { $0.id == target && $0.session == draftKey.pane }) else { return [] }
        return photoHistory.filter { $0.key == draftKey }
    }

    private func rememberPhoto(_ data: Data, id: UUID, key: DraftKey) {
        guard !photoHistory.contains(where: { $0.id == id }) else { return }
        var history = photoHistory
        history.append(PastedPhoto(id: id, key: key, data: data))
        var bytes = history.reduce(0) { $0 + $1.data.count }
        while history.count > 12 || bytes > 24 * 1024 * 1024 {
            bytes -= history.removeFirst().data.count
        }
        photoHistory = history
        reconcilePhotos()
    }

    private var photoKey: DraftKey?
    private var photoTarget = ""
    var retryPhoto: Data? { currentBatch?.remaining.first }
    var currentBatch: PhotoBatch? {
        // The composer is disabled during a send. Keep the active queue visible
        // without enabling input or showing it on a different terminal.
        if let key = photoKey, key == draftKey, target == photoTarget { return batches[key] }
        return composerDestination.flatMap { batches[$0] }
    }
    var canPausePhotos: Bool { uploadingPhotos && (currentBatch?.remaining.count ?? 0) > 1 }
    func discardPhoto() {
        if let item = currentBatch { discardRecovery(item.id) }
    }
    private struct Removed {
        let key: DraftKey
        let paste: PasteItem?
        let photos: PhotoBatch?
        let deadline = ContinuousClock.now.advanced(by: .seconds(8))
    }
    @Published private var removed: Removed?
    private var removalTimer: Task<Void, Never>?
    func canUndoRemoval(on computer: String) -> Bool {
        guard let item = removed, item.key.computer == computer, item.deadline > .now else { return false }
        if let group = item.photos {
            return batches[item.key] == nil && batches.count < 12 &&
                batches.values.reduce(group.bytes) { $0 + $1.bytes } <= 32 * 1024 * 1024
        }
        return pastes[item.key] == nil && pastes.count < 16
    }
    func undoRemoval(on computer: String) {
        guard canUndoRemoval(on: computer), let item = removed else { return }
        if let photos = item.photos { batches[item.key] = photos }
        if let paste = item.paste { pastes[item.key] = paste }
        removed = nil
    }
    func discardRecovery(_ id: UUID) {
        if let (key, paste) = pastes.first(where: { $0.value.id == id }) {
            removed = Removed(key: key, paste: paste, photos: nil)
            pastes[key] = nil
        } else if let (key, group) = batches.first(where: { $0.value.id == id }), key != photoKey {
            removed = Removed(key: key, paste: nil, photos: group)
            batches[key] = nil
        } else { return }
        removalTimer?.cancel()
        removalTimer = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(8)) } catch { return }
            self?.removed = nil
        }
    }
    var canRecoverPaste: Bool { composerDestination.flatMap { pastes[$0] } != nil }
    func recoverPaste() {
        guard let key = composerDestination, draft.isEmpty, let item = pastes.removeValue(forKey: key) else { return }
        draft = item.text
    }
    func discardPaste() {
        if let key = composerDestination, let item = pastes[key] { discardRecovery(item.id) }
    }
    private func clearRecovery(for pin: String? = nil) {
        if let key = removed?.key, pin == nil ? !key.persistent : key.computer == pin { removed = nil }
        pastes = pastes.filter { pin == nil ? $0.key.persistent : $0.key.computer != pin }
        batches = batches.filter { pin == nil ? $0.key.persistent : $0.key.computer != pin }
    }
    @Published var error = ""
    @Published private var computerOrder = UserDefaults.standard.stringArray(forKey: "phone.computerOrder") ?? [] {
        didSet { UserDefaults.standard.set(computerOrder, forKey: "phone.computerOrder") }
    }

    // Display order must never change the selected record in Keychain.
    var orderedComputers: [Invite] {
        guard !computerOrder.isEmpty else { return computers }
        let pins = Set(computerOrder)
        return computerOrder.compactMap { pin in computers.first { $0.pin == pin } }
            + computers.filter { !pins.contains($0.pin) }
    }

    func moveComputers(from offsets: IndexSet, to end: Int) {
        var pins = orderedComputers.map(\.pin)
        pins.move(fromOffsets: offsets, toOffset: end)
        computerOrder = pins
    }

    func moveProjects(from offsets: IndexSet, to end: Int) {
        projectLinks.move(fromOffsets: offsets, toOffset: end)
    }

    @Published private var sizes = UserDefaults.standard.dictionary(forKey: "phone.computerSizes") as? [String: Double] ?? [:] {
        didSet { UserDefaults.standard.set(sizes, forKey: "phone.computerSizes") }
    }

    func fontSize(default fallback: Double) -> Double {
        guard let pin = activePin else { return fallback }
        return sizes[pin] ?? fallback
    }

    func setFontSize(_ value: Double) {
        guard let pin = activePin, computers.contains(where: { $0.pin == pin }) else { return }
        sizes[pin] = min(24, max(10, value))
    }

    func projectPath(_ pane: Pane) -> String? {
        guard control, !switching, let key = pane.launchFolder,
              panes.contains(where: { $0.session == pane.session && $0.id == pane.id && $0.launchFolder == key })
        else { return nil }
        return projects.first { $0.id == key }?.name
    }

    @Published private(set) var computers = PairedComputer.read() ?? []
    var saved: Invite? { computers.first }
    @Published private(set) var online: [String: Invite] = [:]
    @Published private(set) var searching = false
    private var discovery: ComputerDiscovery?
    private var choosing = false
    private var draftComputer = ""
    private var current: Invite?
    var connectionHost: String? {
        guard let computer = current ?? saved else { return nil }
        return computers.count > 1 ? computer.address : computer.host
    }
    @Published private var computerAliases = UserDefaults.standard.dictionary(forKey: "computerAliases") as? [String: String] ?? [:]

    func computerName(_ record: Invite) -> String {
        let name = computerAliases[record.pin] ?? record.title
        let peers = computers.filter { (computerAliases[$0.pin] ?? $0.title) == name }
        guard peers.count > 1 else { return name }
        let address = name + " · " + record.address
        let same = peers.filter { $0.address == record.address }.map(\.pin).sorted()
        guard same.count > 1, let position = same.firstIndex(of: record.pin) else { return address }
        return address + " #\(position + 1)"
    }
    func computerAlias(_ record: Invite) -> String { computerAliases[record.pin] ?? "" }

    func renameComputer(_ record: Invite, to value: String) {
        guard computers.contains(where: { $0.pin == record.pin }) else { return }
        let name = String(value.trimmingCharacters(in: .whitespacesAndNewlines).prefix(60))
        computerAliases[record.pin] = name.isEmpty ? nil : name
        UserDefaults.standard.set(computerAliases, forKey: "computerAliases")
    }

    var activeName: String? { (current ?? saved).map(computerName) }
    var activePin: String? { current?.pin ?? saved?.pin }
    private var retry: Task<Void, Never>?
    private var attempts = 0
    var unavailablePreferred: Invite? {
        guard autoRetry, attempts > 0, reconnectMode == .selected, screen == nil,
              let saved, saved.pin == preferredPin else { return nil }
        return saved
    }
    private var resumeOnActive: Search?
    private var reconnectMode: Search = .selected
    private var waitingForRoute = false
    private var pathMonitor: NWPathMonitor?
    private var pathChanged: Task<Void, Never>?

    private var routeDescription: String?
    private var networkClass = "其他网络"
    private var constrainedPath = false
    private var economyRouting: Bool { constrainedPath || ProcessInfo.processInfo.isLowPowerModeEnabled }
    private var routeScope: String { (activePin ?? "") + "." + networkClass }
    private var scores: [String: RouteWindow] = [:]
    private var lastSwitch: ContinuousClock.Instant?
    @Published private(set) var heartbeats = RouteWindow()
    @Published private(set) var relayHops: [Int] = []
    @Published private(set) var desktopPath = ""
    @Published private(set) var reconnectPreview: String?
    private var previewExpiry: Task<Void, Never>?

    private func retainPreview(_ text: String?) {
        previewExpiry?.cancel()
        reconnectPreview = text.map { String($0.suffix(6000)) }
        guard reconnectPreview != nil else { return }
        previewExpiry = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(6)) } catch { return }
            self?.reconnectPreview = nil
        }
    }

    private static func routeHash(_ host: String) -> String {
        Data(SHA256.hash(data: Data(host.utf8))).base64EncodedString()
    }

    private func rememberedHost(_ record: Invite) -> String? {
        guard record.preferredRoute == nil, record.routes.count > 1,
              let best = UserDefaults.standard.string(forKey: "bestRoute." + record.pin + "." + networkClass)
        else { return nil }
        return record.routes.first { Self.routeHash($0) == best }
    }

    private func observeRoute(_ ws: NWConnection) {
        routeDescription = nil
        pathMonitor?.cancel()
        let monitor = NWPathMonitor()
        pathMonitor = monitor
        monitor.pathUpdateHandler = { [weak self, weak ws] path in
            Task { @MainActor in
                guard let self, let ws else { return }
                let kind = path.status != .satisfied ? "离线" : path.usesInterfaceType(.wifi) ? "Wi-Fi" :
                    path.usesInterfaceType(.cellular) ? "蜂窝网络" :
                    path.usesInterfaceType(.wiredEthernet) ? "有线网络" : "其他网络"
                self.updatePath(ws, kind: kind, reachable: path.status == .satisfied, constrained: path.isConstrained)
            }
        }
        monitor.start(queue: .main)
    }

    private func updatePath(_ ws: NWConnection, kind: String, reachable: Bool, constrained: Bool) {
        guard socket === ws, autoRetry else { return }
        constrainedPath = constrained
        if routeDescription != kind {
            if reachable {
                let changed = networkClass != kind
                networkClass = kind
                if changed {
                    cancelRouteTests()
                    heartbeats = RouteWindow()
                    routeTimes = [:]
                    lastRouteTest = nil
                }
            }
            trace("网络 · " + kind + (current?.isTailscale == true ? " · Tailscale" : ""))
            routeDescription = kind
        }
        routeChanged(ws, reachable: reachable)
    }

    private func routeChanged(_ ws: NWConnection, reachable: Bool) {
        pathChanged?.cancel()
        if suspension != nil { retestOnReturn = true; return }
        guard reachable, screen != nil else { return }
        scheduleRouteTest(pathChange: true)
        // Keep working connections intact, including Tailscale roaming.
        let observed = lastResponse
        pathChanged = Task {
            try? await Task.sleep(for: .seconds(3))
            guard !Task.isCancelled, socket === ws, lastResponse == observed,
                  !sending, !switching else { return }
            lost("网络已切换，正在恢复原电脑连接", cause: .route)
            issue = .network
        }
        // A probe sent on the previous path cannot validate this one.
        pingStarted = nil
        ping(ws)
    }

    @Published private(set) var autoRetry = false
    @Published private(set) var retryAt: Date?
    private var didStart = false

    @Published private(set) var preferredPin = UserDefaults.standard.string(forKey: "preferredComputerPin")

    func prefer(_ pin: String?) {
        preferredPin = pin
        UserDefaults.standard.set(pin, forKey: "preferredComputerPin")
    }

    func startOnce() {
        guard !didStart else { return }
        didStart = true
        retryCleanup()
        if let preferredPin {
            guard computers.contains(where: { $0.pin == preferredPin }) else {
                status = "首选电脑不可用，请手动选择电脑"
                return
            }
            // Use the explicit-selection retry path, including after backgrounding.
            if saved?.pin == preferredPin { reconnect() }
            else { switchComputer(preferredPin) }
        } else {
            discover(.automatic)
        }
    }

    private weak var connectionPin: CertificatePin?
    // Keep both the active and prewarmed WebSockets independent of UI layout.
    private let transportQueue = DispatchQueue(label: "terminal.phone.transport", qos: .userInitiated)
    private var socket: NWConnection?
    private(set) var txBytes = 0
    private(set) var rxBytes = 0
    private var heartbeat: Task<Void, Never>?
    private var lastResponse = ContinuousClock.now
    private var pingStarted: ContinuousClock.Instant?
    @Published private(set) var latency: Int?
    @Published private(set) var slowResponse = false

    private func ping(_ ws: NWConnection) {
        if let pingStarted {
            guard pingStarted.duration(to: .now) >= .seconds(3) else { return }
            if !slowResponse { trace("心跳未响应 · 重新探测") }
            latency = nil
            heartbeats.add(-1)
            if heartbeats.degraded || heartbeats.needsRelayRecovery { scheduleRouteTest() }
            slowResponse = true
        }
        pingStarted = .now
        send(["ping": true], on: ws)
    }

    private(set) var heartbeatDeliveryMS = 0

    private func receivedPong(at arrival: ContinuousClock.Instant) {
        // A queued reply can predate the probe sent after a path change.
        guard let pingStarted, arrival >= pingStarted else { return }
        let delay = arrival.duration(to: .now).components
        heartbeatDeliveryMS = Int(delay.seconds * 1000 + delay.attoseconds / 1_000_000_000_000_000)
        let elapsed = pingStarted.duration(to: arrival).components
        let ms = Int(elapsed.seconds * 1000 + elapsed.attoseconds / 1_000_000_000_000_000)
        self.pingStarted = nil
        latency = max(1, ms)
        if slowResponse != (ms >= 350) || ms >= 1000 || heartbeatDeliveryMS >= 350 {
            trace("心跳往返 \(ms) ms · 手机处理等待 \(heartbeatDeliveryMS) ms")
        }
        slowResponse = ms >= 350
        heartbeats.add(max(1, ms))
        if slowResponse || heartbeats.degraded { scheduleRouteTest() }
    }
    private struct Submission {
        let id = UUID()
        let target: String
        let key: DraftKey?
        let execute: Bool
        let content: String
        var interrupted = false
        var ticket: String?
        var wasUncertain = false
    }
    @Published private var returnRetry: Submission?
    var canRetryReturn: Bool {
        guard let item = returnRetry else { return false }
        return item.key == composerDestination && item.target == target && item.content == draft
            && item.ticket != nil && !inputBusy && control && !switching && !sending
    }

    enum PendingStage: String {
        case text = "文字未确认，回车未发送"
        case input = "文字未确认"
        case entered = "文字已输入，回车未发送"
        case returned = "文字已输入，回车未确认"
    }
    private var stages: [DraftKey: (digest: Data, stage: PendingStage)] = [:]
    private func stage(for key: DraftKey, text: String) -> PendingStage? {
        guard let item = stages[key], item.digest == fingerprint(text) else { return nil }
        return item.stage
    }
    private func recordStage(_ value: PendingStage, for item: Submission) {
        guard let key = item.key else { return }
        pendingStage = value
        stages[key] = (fingerprint(item.content), value)
        if key == draftKey && draft == item.content && key.persistent && autosaveDrafts {
            saveDraft(draft, key: key)
        }
    }
    private func prepareReturn(_ item: Submission) -> Bool {
        recordStage(.returned, for: item)
        guard let key = item.key, key.persistent, autosaveDrafts, failedDrafts[key] != nil else { return true }
        // The disk copy may still say no Return was sent. Keep that true.
        recordStage(.entered, for: item)
        return false
    }

    @Published private var pendingStage: PendingStage = .text
    var uncertainNotice: String? {
        guard !sending, !draft.isEmpty, let key = draftKey, isUncertain(draft, key) else { return nil }
        guard let stage = stage(for: key, text: draft) else { return "上次发送结果未知，请先核对终端" }
        return stage.rawValue + "，请先核对终端"
    }

    private var pendingText: Submission?
    private var awaitingSubmission: Submission?
    // Keep only the last unconfirmed composer submission in memory. A direct
    // keystroke never enters this buffer. Recovery never writes to the socket.
    @Published private var unconfirmed: Submission?

    struct ComposerContext: Equatable {
        let menu: MenuContext
        let key: DraftKey
    }

    var composerContext: ComposerContext? {
        guard let key = composerDestination, !missingSession else { return nil }
        return ComposerContext(menu: menuContext, key: key)
    }

    struct DraftReplacement<Value> {
        let origin: ComposerContext
        let revision: Int
        let value: Value
    }

    func replacement<Value>(for value: Value) -> DraftReplacement<Value>? {
        guard let origin = composerContext else { return nil }
        return DraftReplacement(origin: origin, revision: draftRevision, value: value)
    }

    func canReplace<Value>(_ request: DraftReplacement<Value>) -> Bool {
        composerContext == request.origin && draftRevision == request.revision
    }

    typealias RecoveryRequest = DraftReplacement<UUID>

    var recoveryRequest: RecoveryRequest? {
        guard let unconfirmed, unconfirmed.key == composerDestination else { return nil }
        return replacement(for: unconfirmed.id)
    }

    func restoreSubmission(_ request: RecoveryRequest) -> Bool {
        guard canReplace(request), let unconfirmed, unconfirmed.id == request.value else {
            warnMenu("草稿或待恢复文字已变化，未替换草稿")
            return false
        }
        draft = unconfirmed.content
        return true
    }

    struct DictationSession {
        let origin: ComposerContext
        let prefix: String
        fileprivate var revision: Int
    }

    func beginDictation() -> DictationSession? {
        guard let origin = composerContext else { return nil }
        return DictationSession(origin: origin, prefix: draft, revision: draftRevision)
    }

    // Speech returns the whole transcription on every partial result. Only
    // advance the expected revision for writes from this recognition session.
    func applyDictation(_ words: String, session: inout DictationSession) -> Bool {
        guard composerContext == session.origin, draftRevision == session.revision else {
            warnMenu("终端或草稿已变化，听写已停止")
            return false
        }
        draft = session.prefix + words
        session.revision = draftRevision
        return true
    }

    func acceptsSelection(_ origin: ComposerContext) -> Bool {
        guard composerContext == origin, acceptsPhotos, retryPhoto == nil else {
            warnMenu("终端或图片权限已变化，请重新选图")
            return false
        }
        return true
    }

    @Published private var clearedDraft: (key: DraftKey, content: String, until: ContinuousClock.Instant)?
    private var undoTimer: Task<Void, Never>?
    var canUndoClear: Bool {
        guard let item = clearedDraft else { return false }
        return draftKey == item.key && draft.isEmpty && item.until > .now && !sending && !switching
    }

    func discardCurrentDraft() {
        guard !sending, !switching, let draftKey, !draft.isEmpty else { return }
        if unconfirmed?.key == draftKey { unconfirmed = nil }
        let content = draft
        draft = ""
        undoTimer?.cancel()
        clearedDraft = (draftKey, content, .now.advanced(by: .seconds(8)))
        undoTimer = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(8)) } catch { return }
            self?.clearedDraft = nil
        }
    }

    func undoClear() {
        guard canUndoClear, let item = clearedDraft else { return }
        draft = item.content
    }

    struct ResendRequest: Identifiable {
        let revision: Int
        let id = UUID()
        let key: DraftKey
        let destination: String
        let content: String
        let execute: Bool
        let returnTicket: String?
        let uncertain: Bool
        var preview: String {
            let count = content.split(omittingEmptySubsequences: false, whereSeparator: { $0.isNewline }).count
            let summary = content.count <= 320 ? content : String(content.prefix(200)) + "\n…\n" + String(content.suffix(100))
            return "\(count) 行 · \(content.utf8.count) 字节\n" + summary
        }
    }
    @Published var resendRequest: ResendRequest?
    // Keep only fingerprints of uncertain submissions, scoped to the original process.
    private var uncertainInputs: [DraftKey: Set<Data>] = [:]
    private func fingerprint(_ text: String) -> Data { Data(SHA256.hash(data: Data(text.utf8))) }

    private func isUncertain(_ text: String, _ key: DraftKey) -> Bool {
        uncertainInputs[key]?.contains(fingerprint(text)) == true
    }

    private func storedDraft(_ key: DraftKey) throws -> String {
        guard let entry = try DraftStore.load(key) else { return "" }
        draftDates[key] = entry.modified
        if let raw = entry.stage, let value = PendingStage(rawValue: raw), entry.uncertain == true {
            stages[key] = (fingerprint(entry.text), value)
        }
        if entry.uncertain == true { uncertainInputs[key, default: []].insert(fingerprint(entry.text)) }
        return entry.text
    }

    func restoreDraft(_ entry: SavedDraft) {
        guard let key = composerDestination, key.computer == entry.computer else { return }
        if entry.uncertain { uncertainInputs[key, default: []].insert(fingerprint(entry.text)) }
        draft = entry.text
    }

    private func rejectText(_ item: Submission) {
        guard !item.wasUncertain, let key = item.key else { return }
        uncertainInputs[key]?.remove(fingerprint(item.content))
        stages[key] = nil
        unconfirmed = nil
        if key == draftKey, draft == item.content, autosaveDrafts { saveDraft(draft, key: key) }
    }

    private func markUncertain(_ item: Submission?) {
        guard let item, let key = item.key else { return }
        uncertainInputs[key, default: []].insert(fingerprint(item.content))
    }

    func confirmResend(_ request: ResendRequest) {
        guard frozen == nil, request.revision == draftRevision else { return }
        guard control, !inputBlocked, !sending, !switching, request.key == composerDestination, request.destination == target,
              request.content == draft else { return }
        resendRequest = nil
        if let ticket = request.returnTicket {
            guard canRetryReturn, let ws = socket, let item = returnRetry, item.ticket == ticket else {
                error = "输入状态已变化，未补发回车"
                return
            }
            guard prepareReturn(item) else {
                error = "无法保存发送状态，未补发回车，请先核对终端"
                return
            }
            returnRetry = nil
            awaitingSubmission = item
            awaitingReturn = true
            sending = true
            error = ""
            commandStarted = .now
            showDelivery("正在补发回车…")
            send(["key": "return", "target": target, "afterText": ticket], on: ws)
        } else {
            submit(execute: request.execute, confirmed: true)
        }
    }

    private func finishSubmission(_ item: Submission) {
        unconfirmed = nil
        guard let key = item.key else { return }
        uncertainInputs[key]?.remove(fingerprint(item.content))
        stages[key] = nil
        if key == draftKey {
            if draft == item.content { draft = "" }
        } else if drafts[key] == item.content {
            saveDraft("", key: key)
        }
    }
    private var pendingReturn: Task<Void, Never>?

    func connect(_ payload: String) {
        guard !connected, let invite = try? JSONDecoder().decode(Invite.self, from: Data(payload.utf8)),
              invite.endpoint != nil else {
            status = "请扫描 Smart Terminal 生成的二维码"
            return
        }
        start(invite, savedConnection: false)
    }

    private enum Search { case automatic, selected, refresh }

    private struct Snapshot: Codable {
        let counts: PaneCounts
        let date: Date
    }
    @Published private var snapshots: [String: Snapshot] = {
        guard let data = UserDefaults.standard.data(forKey: "phone.counts") else { return [:] }
        return (try? PropertyListDecoder().decode([String: Snapshot].self, from: data)) ?? [:]
    }() {
        didSet { UserDefaults.standard.set(try? PropertyListEncoder().encode(snapshots), forKey: "phone.counts") }
    }
    var summaryDates: [String: Date] { snapshots.mapValues(\.date) }
    @Published private(set) var lastConnected = UserDefaults.standard.dictionary(forKey: "phone.lastConnected") as? [String: Date] ?? [:] {
        didSet { UserDefaults.standard.set(lastConnected, forKey: "phone.lastConnected") }
    }
    @Published private(set) var computerGroups = UserDefaults.standard.dictionary(forKey: "phone.groups") as? [String: String] ?? [:] {
        didSet { UserDefaults.standard.set(computerGroups, forKey: "phone.groups") }
    }
    func groupComputer(_ record: Invite, name: String) {
        guard computers.contains(where: { $0.pin == record.pin }) else { return }
        let group = String(name.trimmingCharacters(in: .whitespacesAndNewlines).prefix(32))
        computerGroups[record.pin] = group.isEmpty ? nil : group
    }

    var attentionComputers: [Invite] {
        func rank(_ computer: Invite) -> Int {
            guard let counts = summary(for: computer) else { return 6 }
            let priority = counts.waiting > 0 ? 0 : counts.failed > 0 ? 1 : 2
            return priority + (staleSummary(computer.pin) ? 3 : 0)
        }
        return orderedComputers.filter { $0.pin != activePin }.sorted { rank($0) < rank($1) }
    }

    func paneContext(_ pane: Pane) -> String {
        let matches = panes.filter { $0.name == pane.name }
        guard matches.count > 1, let position = matches.firstIndex(where: { $0.id == pane.id }) else {
            return pane.project
        }
        return [activeName ?? "", pane.project, pane.window, "#\(position + 1)"]
            .filter { !$0.isEmpty }.joined(separator: " · ")
    }

    func summary(for computer: Invite) -> PaneCounts? {
        if current?.pin == computer.pin && screen != nil {
            return PaneCounts(total: panes.count, waiting: panes.filter { $0.state == "waiting" }.count,
                              running: panes.filter { ["running", "submitted", "output"].contains($0.state) }.count,
                              failed: panes.filter { $0.state == "failed" }.count)
        }
        return snapshots[computer.pin]?.counts
    }

    private var refreshMisses: [String: Int] = [:]
    private var nextProbe: [String: ContinuousClock.Instant] = [:]

    private var verifiedAt: [String: Date] = [:]
    private func fresh(_ date: Date?, at now: Date) -> Bool {
        guard let date else { return false }
        return (0..<75).contains(now.timeIntervalSince(date))
    }

    func staleSummary(_ pin: String, at now: Date = Date()) -> Bool {
        refreshMisses[pin] != nil || online[pin] == nil || !fresh(snapshots[pin]?.date, at: now)
    }

    func summaryAge(_ date: Date, now: Date) -> String {
        let age = now.timeIntervalSince(date)
        if age < 0 || age >= 86400 { return date.formatted(date: .abbreviated, time: .shortened) }
        if age < 60 { return "刚刚更新" }
        return age < 3600 ? "\(Int(age / 60)) 分钟前" : "\(Int(age / 3600)) 小时前"
    }

    // Scope discovery to a visible list. Never resume another computer on a path change.
    func monitorPeers() -> NWPathMonitor {
        let monitor = NWPathMonitor()
        monitor.pathUpdateHandler = { [weak self, weak monitor] path in
            Task { @MainActor in
                guard let self, let monitor, self.peerMonitor === monitor else { return }
                let first = !self.receivedPath
                self.receivedPath = true
                guard !first else { return }
                self.online.removeAll()
                self.verifiedAt.removeAll()
                if path.status == .satisfied { self.refreshComputers() }
                else { self.stopPolling() }
            }
        }
        peerMonitor?.cancel()
        receivedPath = false
        peerMonitor = monitor
        monitor.start(queue: .main)
        return monitor
    }

    private weak var peerMonitor: NWPathMonitor?
    private var receivedPath = false

    private func updateSummary(_ pin: String, counts: PaneCounts?) {
        if let counts {
            snapshots[pin] = Snapshot(counts: counts, date: Date())
            refreshMisses[pin] = nil
            nextProbe[pin] = nil
        } else {
            let misses = min(4, (refreshMisses[pin] ?? 0) + 1)
            refreshMisses[pin] = misses
            // Back off this peer only. Leave room for the discovery deadline.
            nextProbe[pin] = .now.advanced(by: .seconds((30 << (misses - 1)) - 4))
        }
    }

    func pollComputers() {
        guard !searching else { return }
        discover(.refresh, scheduled: true)
    }

    func stopPolling() {
        if searching && !choosing { stopDiscovery() }
    }

    func refreshComputers() {
        guard !choosing else { return }
        discover(.refresh)
    }

    func computerStatus(_ computer: Invite, now: Date = Date()) -> String {
        if screen != nil && current?.pin == computer.pin { return "已连接" }
        if online[computer.pin] != nil && fresh(verifiedAt[computer.pin], at: now) {
            return staleSummary(computer.pin, at: now) ? "在线 · 授权未确认" : "共享可用 · 已授权"
        }
        return searching ? "检测中" : "未发现"
    }

    @Published private(set) var checkRemedy: ComputerDiscovery.Remedy?
    @Published private(set) var checkResult = ""
    @Published private var checkProbe: ComputerDiscovery?
    var checking: Bool { checkProbe != nil }

    func cancelCheck() {
        checkRemedy = nil
        checkProbe?.cancel()
        checkProbe = nil
        checkResult = ""
    }

    func checkConnection() {
        cancelCheck()
        guard let record = saved, record.pin == activePin, record.endpoint != nil else {
            checkResult = "请先选择一台已配对的电脑"
            return
        }
        // An overview query never resumes, replaces or writes to a terminal.
        let probe = ComputerDiscovery([record]) { [weak self] found, done in
            guard done, let self, let probe = self.checkProbe else { return }
            self.checkProbe = nil
            if self.activePin != record.pin { self.checkResult = ""; return }
            self.verifiedAt[record.pin] = found[record.pin] == nil ? nil : Date()
            self.online[record.pin] = found[record.pin]
            if found[record.pin] == nil {
                self.checkRemedy = probe.remedy
                self.checkResult = probe.failureHint ?? "电脑未响应。请检查电脑是否休眠、共享是否开启，以及网络是否可达。"
            } else if self.checkResult.isEmpty {
                self.checkRemedy = .identity
                self.checkResult = "已核对电脑身份，未收到授权统计。请检查配对和桌面版本。"
            }
        }
        probe.report = { [weak self] pin, counts in
            self?.updateSummary(pin, counts: counts)
            self?.checkResult = "网络、电脑身份和共享授权正常 · " + counts.label
        }
        checkProbe = probe
        probe.begin()
    }

    @Published private(set) var routeTimes: [String: Int] = [:]
    @Published private(set) var testingRoutes = false
    private var routeTests: [String: ComputerDiscovery] = [:]
    private var scheduledTest: Task<Void, Never>?
    private var lastRouteTest: ContinuousClock.Instant?
    private var routeComputer: String?
    var currentRoute: String? { current?.host }
    var currentRouteLabel: String {
        guard let current, current.isTailscale, let saved, current.pin == saved.pin else { return "局域网" }
        if saved.routes.dropFirst().contains(current.host) { return "Stellar Relay" }
        if desktopPath == "direct" { return "Tailscale 直连" }
        if desktopPath == "peer-relay" { return "Tailscale 设备中继" }
        return desktopPath.isEmpty ? "电脑原地址" : desktopPath
    }

    @Published private(set) var routeReason = ""
    @Published private var candidateSocket: NWConnection?
    var validatingRoute: Bool { candidateSocket != nil }
    private var candidateTimeout: Task<Void, Never>?
    private var supportsHandover = false
    private var retiringSocket: NWConnection?
    private var handover: (previous: String, manual: Bool)?

    // Only persist a manual choice once the authenticated session delivers a frame.
    private func finishHandover() {
        defer { handover = nil }
        guard handover?.manual == true, var record = saved, let current,
              record.pin == current.pin, record.routes.contains(current.host) else { return }
        record.preferredRoute = current.host
        if let updated = PairedComputer.edit(record) {
            computers = updated
        } else {
            routeReason = "已切换，本次未能保存线路偏好"
            error = routeReason
        }
    }

    private func cancelCandidate(_ reason: String? = nil) {
        candidateTimeout?.cancel()
        candidateTimeout = nil
        if let ws = candidateSocket {
            candidateSocket = nil
            ws.cancel()
            routeReason = reason ?? ""
            if let reason { trace(reason) }
        }
    }

    private func stageRoute(_ route: Invite, reason: String, manual: Bool) {
        guard let url = route.endpoint, canChangeRoute, connected, let original = socket else { return }
        let scope = routeScope
        let expected = supportsHandover ? connectionID : nil
        let pin = CertificatePin()
        let ws = pin.connection(to: url, fingerprint: route.pin)
        candidateSocket = ws
        routeReason = "正在验证候选线路，当前连接仍可用"
        let failure = "候选线路验证失败，保留当前连接"
        candidateTimeout = Task { [weak self, weak ws] in
            do { try await Task.sleep(for: .seconds(6)) } catch { return }
            guard let self, let ws, self.candidateSocket === ws else { return }
            self.cancelCandidate("候选线路超时，保留当前连接")
        }
        let commit: @MainActor (Link) -> Void = { [weak ws, weak original] link in
            guard let ws, link.candidateSocket === ws else { return }
            link.candidateSocket = nil
            link.cancelCandidate()
            guard let original, link.socket === original, link.connected,
                  let previous = link.currentRoute, link.routeScope == scope, let record = link.saved, record.pin == route.pin,
                  record.routes.contains(route.host), manual || record.preferredRoute == nil,
                  link.canChangeRoute, case .ready = ws.state else {
                ws.cancel()
                link.routeReason = "会话状态已变化，保留当前连接"
                if !manual { link.scheduleRouteTest() }
                return
            }
            link.lastSwitch = .now
            link.routeReason = reason
            link.trace(reason)
            let preview = link.screen
            original.stateUpdateHandler = nil
            link.socket = nil
            link.disconnect(keepReading: true)
            link.handover = (previous, manual)
            link.retiringSocket = original
            link.retainPreview(preview)
            link.start(route, savedConnection: true, warmed: (ws, pin), handoverFrom: expected)
        }
        ws.stateUpdateHandler = { [weak self, weak ws] state in
            Task { @MainActor in
                guard let self, let ws, self.candidateSocket === ws else { return }
                switch state {
                case .ready:
                    guard pin.matched == true else { self.cancelCandidate(failure); return }
                    guard let expected else { commit(self); return }
                    self.send(["resume": route.secret, "prepareFrom": expected], on: ws)
                    ws.receiveMessage { [weak self, weak ws] data, _, _, error in
                        Task { @MainActor in
                            guard let self, let ws, self.candidateSocket === ws else { return }
                            guard error == nil, let data,
                                  let reply = try? JSONDecoder().decode([String:String].self, from: data),
                                  reply["prepared"] == expected else { self.cancelCandidate(failure); return }
                            commit(self)
                        }
                    }
                case .failed, .cancelled: self.cancelCandidate(failure)
                default: break
                }
            }
        }
        ws.start(queue: transportQueue)
    }

    var canChangeRoute: Bool {
        suspension == nil && candidateSocket == nil &&
        !sending && !sendingImage && !switching && !inputBusy && keystrokes.isEmpty &&
        inputState != .mine && returnRetry == nil && (!connected || pendingProject == nil) &&
        pendingReturn == nil && pendingText == nil && awaitingSubmission == nil &&
        frozen == nil && resendRequest == nil && !searching && !checking &&
        (!connected || screen != nil)
    }

    func chooseRoute(_ host: String?) {
        guard canChangeRoute, var record = saved, record.pin == activePin else { return }
        if let host, !record.routes.contains(host) { return }
        cancelRouteTests()
        if connected, let host, currentRoute != host, let route = record.moved(to: host) {
            stageRoute(route, reason: "手动选择线路", manual: true)
            return
        }
        record.preferredRoute = host
        guard let records = PairedComputer.edit(record) else {
            error = "无法保存线路偏好"
            return
        }
        computers = records
        routeReason = host == nil ? "自动选择线路" : "手动固定线路"
        if connected && host == nil {
            lastSwitch = nil
            testRoutes(automatic: true)
        } else if !connected && autoRetry {
            disconnect(keepReading: true)
            reconnect()
        }
    }

    private func cancelRouteTests() {
        cancelCandidate()
        scheduledTest?.cancel()
        scheduledTest = nil
        for probe in routeTests.values { probe.cancel() }
        routeTests.removeAll()
        testingRoutes = false
    }

    private var slowRelay: Bool {
        guard let currentRoute, let saved, saved.preferredRoute == nil else { return false }
        return saved.routes.dropFirst().contains(currentRoute) && heartbeats.needsRelayRecovery
    }

    private func scheduleRouteTest(pathChange: Bool = false) {
        guard suspension == nil else { retestOnReturn = true; return }
        let urgent = slowRelay
        let cooldown = pathChange || urgent ? 8 : (economyRouting ? 120 : 25)
        guard let record = saved, record.pin == activePin, record.routes.count > 1,
              record.preferredRoute == nil, !testingRoutes, candidateSocket == nil else { return }
        if pathChange || urgent { scheduledTest?.cancel() }
        else if scheduledTest != nil { return }
        let scope = routeScope
        let settle = urgent ? lastSwitch.map { Duration.seconds(8) - $0.duration(to: .now) } ?? .zero : .zero
        let wait = max(Duration.seconds(2), settle, lastRouteTest.map {
            Duration.seconds(cooldown) - $0.duration(to: .now)
        } ?? .zero)
        scheduledTest = Task { [weak self] in
            do { try await Task.sleep(for: wait) } catch { return }
            while !Task.isCancelled {
                guard let self else { return }
                guard self.connected, self.routeScope == scope, self.saved?.pin == record.pin,
                      self.saved?.preferredRoute == nil else { self.scheduledTest = nil; return }
                if self.canChangeRoute {
                    self.scheduledTest = nil
                    self.testRoutes(automatic: true)
                    return
                }
                if self.routeReason != "会话忙，空闲后测速" { self.routeReason = "会话忙，空闲后测速" }
                do { try await Task.sleep(for: .seconds(3)) } catch { return }
            }
        }
    }

    func testRoutes(automatic: Bool = false) {
        guard candidateSocket == nil, !testingRoutes, !searching, !checking, let saved, saved.pin == activePin,
              saved.routes.count > 1 else { return }
        cancelRouteTests()
        routeTimes = [:]
        testingRoutes = true
        lastRouteTest = .now
        let scope = routeScope
        let targets = saved.routes.compactMap { saved.moved(to: $0) }
        guard targets.count > 1 else { testingRoutes = false; return }
        for var candidate in targets {
            let host = candidate.host
            candidate.magicDNS = nil
            candidate.preferredRoute = nil
            candidate.relayHosts = nil
            let start = ContinuousClock.now
            let probe = ComputerDiscovery([candidate]) { [weak self] found, done in
                guard let self, done, self.routeTests.removeValue(forKey: host) != nil else { return }
                let elapsed = start.duration(to: .now).components
                let ms = Int(elapsed.seconds * 1000 + elapsed.attoseconds / 1_000_000_000_000_000)
                self.routeTimes[host] = found[saved.pin] == nil ? -1 : max(1, ms)
                guard self.routeTests.isEmpty else { return }
                self.testingRoutes = false
                guard self.routeScope == scope, self.saved?.pin == saved.pin,
                      self.saved?.routes == saved.routes else { return }
                var ranking: [String: Int] = [:]
                for (ip, time) in self.routeTimes {
                    let key = scope + "." + ip
                    self.scores[key, default: RouteWindow()].add(time)
                    if time > 0 { ranking[ip] = self.scores[key]!.score(time) }
                }
                guard let best = ranking.min(by: { $0.value < $1.value }) else {
                    self.routeReason = "本轮测速均未成功，保留当前连接"
                    return
                }
                UserDefaults.standard.set(Self.routeHash(best.key), forKey: "bestRoute." + scope)
                guard automatic else { return }
                guard self.canChangeRoute else { self.scheduleRouteTest(); return }
                // A fresh relay handshake can be quick even when the current
                // tunnel stalls. Preflight the desktop before retiring the relay.
                if self.connected, self.slowRelay, let direct = self.routeTimes[saved.host],
                   (1...600).contains(direct), self.lastSwitch.map({ $0.duration(to: .now) >= .seconds(8) }) ?? true {
                    self.stageRoute(saved, reason: "中继响应慢，切回电脑原地址", manual: false)
                    return
                }
                if self.currentRoute == saved.host, !self.heartbeats.degraded,
                   let latest = self.heartbeats.samples.last, (1..<350).contains(latest) {
                    self.routeReason = "电脑原地址响应正常，保留当前连接"
                    return
                }
                if let active = self.currentRoute, ranking[active] == nil {
                    self.routeReason = "当前线路本轮测速未成功，保留可用连接"
                } else {
                    self.routeReason = best.key == self.currentRoute ? "当前线路测速最佳" : "优势不足或刚切换，保留当前线路"
                }
                guard self.connected,
                      self.saved?.preferredRoute == nil, let active = self.currentRoute,
                      let old = ranking[active], let oldMS = self.routeTimes[active],
                      let bestMS = self.routeTimes[best.key],
                      RouteWindow.worthSwitching(from: old, to: best.value),
                      RouteWindow.worthSwitching(from: oldMS, to: bestMS),
                      self.lastSwitch.map({ $0.duration(to: .now) >= .seconds(45) }) ?? true,
                      let route = saved.moved(to: best.key) else { return }
                self.stageRoute(route, reason: "自动切换 · 握手 \(oldMS) → \(bestMS) ms", manual: false)
            }
            routeTests[host] = probe
            probe.begin()
        }
    }

    private func stopDiscovery() {
        discovery?.cancel()
        discovery = nil
        searching = false
        choosing = false
    }

    var canTryOtherRoutes: Bool {
        !connected && !sending && !sendingImage && !checking && !choosing &&
            saved?.preferredRoute != nil && (saved?.routes.count ?? 0) > 1
    }

    func tryOtherRoutesOnce() {
        guard canTryOtherRoutes else { return }
        attempts = 0
        discover(.selected, temporary: true)
    }

    private func discover(_ mode: Search, scheduled: Bool = false, temporary: Bool = false) {
        guard suspension == nil, var saved = self.saved else { return }
        if temporary { saved.preferredRoute = nil }
        stopDiscovery()
        if mode != .refresh, attempts > 0,
           let index = incidents.firstIndex(where: { $0.pin == saved.pin && $0.seconds == nil }) {
            incidents[index].retries += 1
            trace("第 \(incidents[index].retries) 次重试")
        }
        let records = mode == .selected ? [saved] : [saved] + computers.filter { $0.pin != saved.pin }
        let candidates = records.filter { record in
            if screen != nil && record.pin == current?.pin { return false }
            if scheduled, let due = nextProbe[record.pin], due > .now { return false }
            return true
        }
        guard !candidates.isEmpty else { return }
        searching = true
        choosing = mode != .refresh
        if choosing {
            pathMonitor?.cancel()
            pathMonitor = nil
            waitingForRoute = false
            reconnectMode = mode
            autoRetry = true
            retry?.cancel()
            retryAt = nil
            status = "正在查找已配对的电脑…"
        }
        if mode == .automatic { online.removeAll() }
        if mode == .selected { online[saved.pin] = nil }
        var updated: [String: PaneCounts] = [:]
        discovery = ComputerDiscovery(candidates) { [weak self] found, done in
            guard let self else { return }
            if mode != .refresh { self.online.merge(found) { _, new in new } }
            // Give the most recently selected computer first refusal, even if
            // another machine responds earlier. Never roam during a session.
            guard done || (self.choosing && found[saved.pin] != nil) else { return }
            if mode == .refresh {
                for record in candidates {
                    self.verifiedAt[record.pin] = found[record.pin] == nil ? nil : Date()
                    self.online[record.pin] = found[record.pin]
                    self.updateSummary(record.pin, counts: updated[record.pin])
                }
            }
            self.stopDiscovery()
            guard mode != .refresh, !self.connected else { return }
            let chosen = records.compactMap { found[$0.pin] }.first
            if let chosen {
                self.start(chosen, savedConnection: true)
                if temporary {
                    self.routeReason = "仅本次自动选择，下次重连仍使用固定线路"
                    return
                }
                self.routeReason = chosen.preferredRoute == nil ? "自动选择 · 线路已通过电脑身份验证" : "使用手动固定的线路"
            } else if mode == .selected {
                self.start(saved.candidates.first ?? saved, savedConnection: true)
                self.routeReason = "未找到可用候选，重试已保存的线路"
            } else {
                self.lost("未发现在线电脑。请在电脑的「终端 → 手机共享管理」检查共享，并确认网络互通。", cause: .discovery, automatic: true)
            }
        }
        if mode == .refresh {
            discovery?.report = { pin, counts in updated[pin] = counts }
        }
        if mode != .refresh { discovery?.favoredHost = rememberedHost(saved) }
        discovery?.begin()
    }

    func reconnect() {
        guard saved != nil, !connected else { return }
        attempts = 0
        discover(.selected)
    }

    @Published private var previousPin: String?
    var returnComputer: Invite? {
        guard screen == nil, let previousPin, previousPin != saved?.pin else { return nil }
        return computers.first { $0.pin == previousPin }
    }

    func switchComputer(_ pin: String) {
        guard !sending, !switching, let computer = computers.first(where: { $0.pin == pin }) else { return }
        if current?.pin == pin && screen != nil { return }
        guard let records = PairedComputer.edit(computer) else {
            error = "无法更新钥匙串中的配对"
            status = error
            return
        }
        if screen != nil, let origin = current?.pin, computers.contains(where: { $0.pin == origin }) {
            previousPin = origin
        }
        disconnect(keepReading: true)
        computers = records
        reconnect()
    }

    func connectManually(_ address: String) {
        guard !connected, let candidate = saved?.moved(to: address.trimmingCharacters(in: .whitespacesAndNewlines)) else {
            status = "请输入原配对网络类型的 IPv4 或 IPv6 地址"
            return
        }
        disconnect()
        start(candidate, savedConnection: true)
    }

    private func rememberEndpoint(_ reply: [String: Any]) {
        guard autoRetry, let current,
              let savedRecord = computers.first(where: { $0.pin == current.pin }) else { return }
        var record = savedRecord
        let hops = reply["relayHops"] as? [Int] ?? []
        let cleanHops = hops.count == 2 && hops.allSatisfy({ (1..<60000).contains($0) }) ? hops : []
        if relayHops != cleanHops { relayHops = cleanHops }
        let path = reply["desktopPath"] as? String ?? ""
        let verified = path.range(of: #"^(direct|peer-relay|DERP\([a-z0-9-]{1,12}\))$"#, options: .regularExpression) != nil ? path : ""
        if desktopPath != verified { desktopPath = verified }
        if let host = reply["desktopHost"] as? String, current.isTailscale,
           Invite.networkKind(host) == .tailscale, let relays = reply["relayHosts"] as? [String] {
            record.host = host
            record.relayHosts = relays
            record.relayHosts = Array(record.routes.dropFirst())
            if let selected = record.preferredRoute, !record.routes.contains(selected) {
                record.preferredRoute = nil
            }
        } else if !savedRecord.routes.dropFirst().contains(current.host) {
            record.host = current.host
        }
        if let name = reply["computer"] as? String, !name.isEmpty {
            record.name = String(name.prefix(80))
        }
        if record.isTailscale, let dns = reply["magicDNS"] as? String, ComputerDiscovery.validDNS(dns) {
            record.magicDNS = dns
        }
        guard saved?.pin != record.pin || savedRecord.host != record.host ||
              savedRecord.name != record.name || savedRecord.magicDNS != record.magicDNS ||
              savedRecord.relayHosts != record.relayHosts || savedRecord.preferredRoute != record.preferredRoute else { return }
        if let records = PairedComputer.edit(record) {
            computers = records
            self.current = record.moved(to: current.host) ?? current
            if record.routes != savedRecord.routes {
                cancelRouteTests()
                routeTimes = [:]
                if record.routes.count > 1 && record.preferredRoute == nil { scheduleRouteTest() }
            }
        } else {
            error = "无法保存更新后的电脑地址"
        }
    }

    @Published private(set) var pendingCleanup = UserDefaults.standard.stringArray(forKey: "pendingPhoneCleanup") ?? []

    func retryCleanup() {
        guard !pendingCleanup.isEmpty, let paired = PairedComputer.read() else { return }
        pendingCleanup = pendingCleanup.filter { pin in
            guard !paired.contains(where: { $0.pin == pin }) else { return false }
            var failed = false
            do { failed = try !DraftStore.clear(pin).isEmpty } catch { failed = true }
            do { try DraftStore.saveCommands([], for: pin) } catch { failed = true }
            return failed
        }
        UserDefaults.standard.set(pendingCleanup, forKey: "pendingPhoneCleanup")
    }

    private func matchesSelection(_ record: Invite) -> Bool {
        guard !connected, !autoRetry, saved?.pin == record.pin, saved?.secret == record.secret,
              let stored = PairedComputer.read()?.first, stored.pin == record.pin, stored.secret == record.secret else {
            status = "连接或配对已变化，操作已取消。请重新选择电脑。"
            return false
        }
        return true
    }

    func forget(_ saved: Invite) {
        guard matchesSelection(saved) else { return }
        disconnect()
        guard let records = PairedComputer.edit(saved, removing: true) else {
            status = "无法移除钥匙串中的配对"
            return
        }
        for kind in ["Wi-Fi", "蜂窝网络", "有线网络", "其他网络"] {
            UserDefaults.standard.removeObject(forKey: "bestRoute." + saved.pin + "." + kind)
        }
        scores = scores.filter { !$0.key.hasPrefix(saved.pin + ".") }
        clearRecovery(for: saved.pin)
        if preferredPin == saved.pin { prefer(nil) }
        renameComputer(saved, to: "")
        computers = records
        pendingCleanup.append(saved.pin)
        UserDefaults.standard.set(pendingCleanup, forKey: "pendingPhoneCleanup")
        stages = stages.filter { $0.key.computer != saved.pin }
        uncertainInputs = uncertainInputs.filter { $0.key.computer != saved.pin }
        cleanupFailures[saved.pin] = nil
        discardDraftCache(for: saved.pin)
        retryCleanup()
        verifiedAt[saved.pin] = nil
        snapshots[saved.pin] = nil
        lastConnected[saved.pin] = nil
        computerGroups[saved.pin] = nil
        folded = folded.filter { !$0.hasPrefix(saved.pin + ".") }
        UserDefaults.standard.set(Array(folded), forKey: "phone.folded")
        computerOrder.removeAll { $0 == saved.pin }
        sizes[saved.pin] = nil
        nextProbe[saved.pin] = nil
        refreshMisses[saved.pin] = nil
        projectLinks.removeAll { $0.pin == saved.pin }
        bookmarks.removeAll { $0.key.computer == saved.pin }
        incidents.removeAll { $0.pin == saved.pin }
        connectionEvents.removeAll { $0.pin == saved.pin }
        UserDefaults.standard.removeObject(forKey: "lastPane." + saved.pin)
        UserDefaults.standard.removeObject(forKey: "favoriteProjects." + saved.pin)
        UserDefaults.standard.removeObject(forKey: "pinnedPanes." + saved.pin)
        UserDefaults.standard.removeObject(forKey: "recentSessions." + saved.pin)
        UserDefaults.standard.removeObject(forKey: "phone.inputModes." + saved.pin)
        UserDefaults.standard.removeObject(forKey: "paneAliases." + saved.pin)
        aliases = [:]
        recentSessions = []
        status = "已移除 " + saved.address + "。请在对应电脑上撤销授权。"
    }

    @Published private(set) var shareEndsAt: Date?
    private var deadlineID: Double?
    private var expiryPin: String?
    private var expiryTask: Task<Void, Never>?

    private func scheduleExpiryReminder() {
        let center = UNUserNotificationCenter.current()
        let identifier = "phone.shareExpiry"
        center.removePendingNotificationRequests(withIdentifiers: [identifier])
        guard notifications, let end = shareEndsAt, end.timeIntervalSinceNow > 301 else { return }
        let content = UNMutableNotificationContent()
        content.title = "Stellar Terminal"
        content.body = "按上次连接时的设置，共享将在 5 分钟后结束。"
        content.sound = .default
        let trigger = UNTimeIntervalNotificationTrigger(timeInterval: end.timeIntervalSinceNow - 300, repeats: false)
        center.add(UNNotificationRequest(identifier: identifier, content: content, trigger: trigger), withCompletionHandler: nil)
    }

    private func clearExpiry() {
        guard deadlineID != nil else { return }
        expiryTask?.cancel()
        expiryTask = nil
        shareEndsAt = nil
        scheduleExpiryReminder()
        deadlineID = nil
        expiryPin = nil
    }

    private func updateExpiry(_ reply: [String: Any]) {
        // A running share may be extended beyond the longest initial preset.
        guard let seconds = reply["remaining"] as? Double, let id = reply["shareDeadline"] as? Double,
              seconds.isFinite, seconds >= 0, seconds <= 365 * 86400 else { clearExpiry(); return }
        guard id != deadlineID || expiryPin != current?.pin else { return }
        clearExpiry()
        deadlineID = id
        expiryPin = current?.pin
        shareEndsAt = Date().addingTimeInterval(seconds)
        scheduleExpiryReminder()
        expiryTask = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(seconds)) } catch { return }
            guard let self, self.deadlineID == id else { return }
            switch self.suspension {
            case .parked: self.closeForBackground()
            case .probing:
                self.closeForBackground()
                self.foreground()
            case nil: self.endShare("expired")
            }
        }
    }

    private func endShare(_ reason: String) {
        let message: String
        switch reason {
        case "expired": message = "共享已到期。请在电脑上重新开启共享后再连接。"
        case "revoked": message = "电脑已撤销这台手机的授权。请重新扫码配对。"
        default: message = "电脑已停止共享。请在电脑上重新开启共享后再连接。"
        }
        let uncertain = sending
        record(reason == "expired" ? .expired : reason == "revoked" ? .pairing : .stopped)
        disconnect(message)
        issue = reason == "revoked" ? .pairing : .service
        if uncertain { status = message + " " + status }
    }

    // A suspended process cannot rely on timers firing. Check the monotonic
    // deadline again on activation, before accepting any user input.
    private enum Suspension: Equatable {
        case parked(ContinuousClock.Instant)
        case probing(UUID)
    }
    @Published private var suspension: Suspension?
    private var suspensionTimer: Task<Void, Never>?
    private var backgroundTask: UIBackgroundTaskIdentifier = .invalid
    private var menuEpoch = 0
    private var retestOnReturn = false
    private var deferredFrame: String?
    private var parkedPreview: (pin: String, text: String, until: ContinuousClock.Instant)?
    private static let grace: Duration = .seconds(30)

    private func endBackgroundTask() {
        guard backgroundTask != .invalid else { return }
        let task = backgroundTask
        backgroundTask = .invalid
        UIApplication.shared.endBackgroundTask(task)
    }

    private func expireBackground(_ parked: Suspension) {
        guard suspension == parked else { return }
        trace("系统后台时间已到")
        closeForBackground()
    }

    private func clearSuspension() {
        endBackgroundTask()
        suspensionTimer?.cancel()
        suspensionTimer = nil
        suspension = nil
        retestOnReturn = false
        deferredFrame = nil
    }

    func background() {
        flushDraft()
        if case .parked = suspension { return }
        retainPreview(nil)
        if scheduledTest != nil || testingRoutes || candidateSocket != nil { retestOnReturn = true }
        cancelRouteTests()
        if connected || autoRetry { trace("进入后台") }
        guard autoRetry, connected, screen != nil, let ws = socket, saved?.pin == current?.pin,
              !sending, !switching, commandStarted == nil, pendingText == nil,
              awaitingSubmission == nil, pendingReturn == nil, keystrokes.isEmpty else {
            closeForBackground()
            return
        }
        stopPolling()
        cancelCheck()
        pathChanged?.cancel()
        pathChanged = nil
        menuEpoch &+= 1
        draftRevision &+= 1
        resendRequest = nil
        checkpointReading()
        let parked = Suspension.parked(.now)
        suspension = parked
        // A timer alone does not give a physical device execution time to drain
        // the live session. Never renew this request or start a new connection here.
        backgroundTask = UIApplication.shared.beginBackgroundTask(withName: "Finish terminal session") {
            self.expireBackground(parked)
        }
        if backgroundTask == .invalid { trace("系统未授予后台时间") }
        suspensionTimer?.cancel()
        suspensionTimer = Task { [weak self] in
            do { try await Task.sleep(for: Self.grace) } catch { return }
            guard let self, self.suspension == parked else { return }
            self.closeForBackground()
        }
        // Renew the desktop's 30-second idle deadline once. No background polling.
        pingStarted = nil
        send(["ping": true], on: ws)
    }

    private func closeForBackground() {
        let resume = resumeOnActive ?? (autoRetry && !sending ? reconnectMode : nil)
        if connected || retry != nil || searching {
            let parked = suspension
            let preview = frozen ?? screen
            let pin = current?.pin
            let eligible = resume == .selected && !missingSession && !sending && !sendingImage && !switching
            disconnect("回到前台后可继续连接", retainExpiry: resume != nil)
            if case .parked(let since) = parked, eligible, let pin, let preview {
                parkedPreview = (pin, String(preview.suffix(6000)), since.advanced(by: .seconds(Self.readingLifetime)))
            }
        }
        // Keep the notification, but an offline timer cannot know about desktop renewals.
        if resume != nil {
            expiryTask?.cancel()
            expiryTask = nil
        }
        resumeOnActive = resume
    }

    private func validateReturn(_ ws: NWConnection) {
        let probe = Suspension.probing(UUID())
        suspension = probe
        suspensionTimer?.cancel()
        suspensionTimer = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(2)) } catch { return }
            guard let self, self.suspension == probe else { return }
            self.lost("正在恢复原电脑连接", cause: .route)
        }
        // A delayed JSON heartbeat from before suspension is not a fresh reply.
        let metadata = NWProtocolWebSocket.Metadata(opcode: .ping)
        metadata.setPongHandler(.main) { [weak self, weak ws] error in
            Task { @MainActor in
                guard let self, let ws, self.socket === ws, self.suspension == probe else { return }
                guard error == nil else {
                    self.lost("正在恢复原电脑连接", cause: .route)
                    return
                }
                let changed = self.retestOnReturn
                let frame = self.deferredFrame
                self.clearSuspension()
                self.lastResponse = .now
                self.trace("返回前台 · 复用原连接")
                self.ping(ws)
                if let frame { self.acknowledge(frame, adaptive: true, on: ws) }
                if changed { self.scheduleRouteTest(pathChange: true) }
            }
        }
        let context = NWConnection.ContentContext(identifier: "resume", metadata: [metadata])
        ws.send(content: Data(UUID().uuidString.utf8), contentContext: context,
                isComplete: true, completion: .idempotent)
    }

    func foreground() {
        endBackgroundTask()
        retryCleanup()
        retryDrafts()
        // A warm return has its own in-memory bookmark and monotonic deadline.
        // Leave cold-launch state alone on the first active scene notification.
        if suspension != nil || resumeOnActive != nil {
            UserDefaults.standard.removeObject(forKey: Self.positionKey)
        }
        if case .parked(let since) = suspension {
            if since.duration(to: .now) < Self.grace, let ws = socket,
               saved?.pin == current?.pin, (shareEndsAt?.timeIntervalSinceNow ?? 1) > 0 {
                validateReturn(ws)
                return
            }
            closeForBackground()
        }
        guard let mode = resumeOnActive else { return }
        trace("返回前台 · 恢复连接")
        resumeOnActive = nil
        // Start the short preview timeout on return, not while suspended.
        if let preview = parkedPreview {
            parkedPreview = nil
            guard saved?.pin == preview.pin else {
                disconnect("原电脑已变更，请手动选择电脑")
                return
            }
            if preview.until > .now && (shareEndsAt?.timeIntervalSinceNow ?? 1) > 0 {
                retainPreview(preview.text)
            }
        }
        // Re-arm from the authenticated reply even for an unchanged deadline.
        if let expiryPin {
            guard saved?.pin == expiryPin else {
                disconnect("原电脑已变更，请手动选择电脑")
                return
            }
            clearExpiry()
        }
        attempts = 0
        discover(mode)
    }

    private func start(_ invite: Invite, savedConnection: Bool,
                       warmed: (NWConnection, CertificatePin)? = nil, handoverFrom: String? = nil) {
        guard let url = invite.endpoint else { return }
        txBytes = 0
        rxBytes = 0
        stopDiscovery()
        retry?.cancel()
        retry = nil
        retryAt = nil
        flushDraft()
        if draftComputer != invite.pin {
            photoHistory.removeAll()
            draftKey = nil
            draftComputer = invite.pin
            target = ""
            draft = ""
        }
        if expiryPin != invite.pin { clearExpiry() }
        if routeComputer != invite.pin {
            routeReason = ""
            routeComputer = invite.pin
            lastRouteTest = nil
            lastSwitch = nil
        }
        current = invite
        attemptedAddress = invite.address
        attemptedTailscale = invite.isTailscale
        issue = nil
        restoredPane = false
        expectedSession = savedConnection ? UserDefaults.standard.string(forKey: "lastPane." + invite.pin) : nil
        inputOverrides = UserDefaults.standard.stringArray(forKey: "phone.inputModes." + invite.pin) ?? []
        aliases = UserDefaults.standard.dictionary(forKey: "paneAliases." + invite.pin) as? [String: String] ?? [:]
        recentSessions = UserDefaults.standard.stringArray(forKey: "recentSessions." + invite.pin) ?? []
        pinnedPanes = UserDefaults.standard.stringArray(forKey: "pinnedPanes." + invite.pin) ?? []
        favorites = Set(UserDefaults.standard.stringArray(forKey: "favoriteProjects." + invite.pin) ?? [])
        autoRetry = savedConnection
        let pin = warmed?.1 ?? CertificatePin()
        let ws = warmed?.0 ?? pin.connection(to: url, fingerprint: invite.pin) { [weak self, weak pin] in
            Task { @MainActor in
                guard let self, let pin, self.connectionPin === pin, self.screen == nil,
                      self.status == "正在连接电脑…" else { return }
                self.status = "正在核对电脑身份…"
            }
        }
        connectionPin = pin
        socket = ws
        connected = true
        error = ""
        status = "正在连接电脑…"
        lastResponse = .now
        ws.stateUpdateHandler = { [weak self, weak ws] state in
            Task { @MainActor in
                guard let self, let ws, self.socket === ws else { return }
                switch state {
                case .ready:
                    guard pin.matched == true else {
                        self.record(.pairing)
                        self.disconnect("无法核对电脑证书，已停止连接")
                        return
                    }
                    self.status = savedConnection ? "正在获取共享终端…" : "正在配对…"
                    self.receive(on: ws)
                    if savedConnection {
                        var login = ["resume": invite.secret, "diagnose": "1", "frameAck": "1", "colors": "1"]
                        login["lastPane"] = self.expectedSession
                        login["handoverFrom"] = handoverFrom
                        self.send(login, on: ws)
                    } else {
                        self.send(["secret": invite.secret, "v": 2, "frameAck": "1", "colors": "1"] as [String: Any], on: ws)
                    }
                case .waiting where ws.currentPath?.unsatisfiedReason == .localNetworkDenied:
                    self.record(.permission)
                    self.disconnect("本地网络访问已关闭，请允许 Stellar Terminal 访问本地网络。")
                    self.issue = .localAccess
                case .failed(let problem), .waiting(let problem):
                    if pin.matched == false {
                        self.record(.pairing)
                        self.disconnect("电脑身份与配对记录不符，连接已停止。请先核对电脑和地址。")
                        self.issue = .pairing
                    } else if case .posix(.ETIMEDOUT) = problem {
                        self.connectionTimeout()
                    } else if case .posix(.ECONNREFUSED) = problem {
                        self.lost("电脑拒绝了连接。请在电脑端「终端 → 手机共享管理」开启共享，并核对端口。", cause: .service)
                        self.issue = .service
                    } else if case .posix(let code) = problem, [.ENETDOWN, .ENETUNREACH, .EHOSTUNREACH].contains(code) {
                        self.lost(invite.isTailscale ? "网络不可达。请确认手机与电脑的 Tailscale 均在线且允许互访。" :
                                  "网络不可达。请检查两端是否连接同一局域网，并确认 Wi-Fi 未开启设备隔离。", cause: .network)
                        self.issue = .network
                    } else if case .failed = state {
                        self.lost(self.failure(pin, host: invite.host))
                    }
                case .cancelled:
                    self.lost(self.failure(pin, host: invite.host), retryable: pin.matched != false)
                default: break
                }
            }
        }
        observeRoute(ws)
        if warmed == nil { ws.start(queue: transportQueue) }
        else { ws.stateUpdateHandler?(.ready) }
        heartbeat = Task {
            while !Task.isCancelled && socket === ws {
                try? await Task.sleep(for: .seconds(5))
                guard !Task.isCancelled, socket === ws else { return }
                if suspension != nil { continue }
                // Heartbeats can arrive even if an individual request has no reply.
                // Reconnect to read the authoritative target, never replay input.
                if let commandStarted, commandStarted.duration(to: .now) >= .seconds(15) {
                    lost("操作确认超时，请检查电脑端", cause: .confirmation)
                    return
                }
                if lastResponse.duration(to: .now) >= .seconds(20) {
                    if pin.matched == false {
                        disconnect(failure(pin, host: invite.host))
                        issue = .pairing
                    } else {
                        connectionTimeout()
                    }
                    return
                }
                if !code.isEmpty || screen != nil { ping(ws) }
            }
        }
    }

    private func connectionTimeout() {
        lost("电脑未响应。请检查电脑是否休眠、共享是否仍开启，以及网络是否可达。", cause: .timeout)
        issue = .timeout
    }

    private func failure(_ pin: CertificatePin, host: String) -> String {
        if pin.matched == false { return "电脑证书与配对码不一致，已拒绝连接" }
        if !code.isEmpty { return "共享已结束或连接中断，请检查电脑端状态" }
        if pin.matched == true { return "证书指纹已核对，但加密连接或配对未完成" }
        return Invite.networkKind(host) == .tailscale ? "无法连接电脑，请确认两端 Tailscale 在线且允许互访" :
            "无法连接电脑，请检查本地网络权限、Wi-Fi 设备隔离或 VPN 路由"
    }

    private func acknowledge(_ frame: String, adaptive: Bool, on ws: NWConnection) {
        // Let the desktop coalesce output while away. Its control, target and
        // permission changes still bypass frame throttling.
        if adaptive && suspension != nil {
            deferredFrame = frame
            return
        }
        var ack: [String: Any] = ["seenFrame": frame]
        if adaptive, (frozen != nil && !remoteScrolling) || economyRouting { ack["economy"] = true }
        send(ack, on: ws)
    }

    private func receive(on ws: NWConnection) {
        ws.receiveMessage { @Sendable [weak self, weak ws] data, context, _, error in
            let arrival = ContinuousClock.now
            let opcode = (context?.protocolMetadata(definition: NWProtocolWebSocket.definition)
                          as? NWProtocolWebSocket.Metadata)?.opcode
            // Decode one message at a time on the socket queue. Apply all state
            // on MainActor in order, retaining receive backpressure.
            let decoded = opcode == .text && error == nil ? data.flatMap {
                try? JSONSerialization.jsonObject(with: $0) as? [String: Any]
            } : nil
            Task { @MainActor in
                guard let self, let ws, self.socket === ws else { return }
                self.rxBytes += data?.count ?? 0
                // A transport EOF can arrive without a WebSocket close frame or NWError.
                if error != nil || opcode == .close || (opcode == nil && data?.isEmpty != false) {
                    self.lost("连接已中断，请确认电脑仍在共享")
                    return
                }
                if opcode == .ping || opcode == .pong {
                    self.receive(on: ws)
                    return
                }
                guard let reply = decoded else {
                    self.disconnect("无法识别电脑返回的消息")
                    return
                }
                self.lastResponse = .now
                if let ticket = reply["presetList"] as? String {
                    self.receivePresets(reply, ticket: ticket)
                    self.receive(on: ws)
                    return
                }
                if let ticket = reply["peek"] as? String {
                    self.finishPeek(ticket, reply["snapshot"] as? String)
                    self.receive(on: ws)
                    return
                }
                if let ticket = reply["click"] as? String {
                    self.finishClick(ticket, accepted: reply["clicked"] as? Bool)
                    self.receive(on: ws)
                    return
                }
                if let ticket = reply["history"] as? String {
                    self.receiveHistory(reply, ticket: ticket)
                    self.receive(on: ws)
                    return
                }
                if reply["pong"] as? Bool == true { self.receivedPong(at: arrival) }
                if let reason = reply["shareEnded"] as? String {
                    self.endShare(reason)
                    return
                }
                if reply["pairingRejected"] as? Bool == true {
                    self.record(.pairing)
                    self.disconnect("电脑未接受原配对。请核对共享端口，确认是原电脑后重新扫码。")
                    self.issue = .pairing
                    return
                }
                if let value = reply["code"] as? String {
                    self.code = value
                    self.status = "请在电脑上核对数字并允许查看"
                }
                if let credential = reply["credential"] as? String, credential.count == 43,
                   let invite = self.current, !self.code.isEmpty {
                    self.status = "正在获取共享终端…"
                    let record = Invite(v: 1, host: invite.host, port: invite.port, pin: invite.pin, secret: credential)
                    if let records = PairedComputer.edit(record) {
                        self.computers = records
                        self.current = record
                        self.autoRetry = true
                    } else {
                        self.error = "未能保存配对。请在电脑上撤销后重新扫码。"
                    }
                }
                if let text = reply["screen"] as? String {
                    self.mouseScope = reply["mouseScope"] as? String
                    let access = reply["presetAccess"] as? Bool
                    if self.presetAccess != access {
                        self.clearPresets()
                        self.presetAccess = access
                    }
                    self.supportsPeek = reply["panePeek"] as? Bool == true
                    if let frame = reply["frameID"] as? String {
                        self.acknowledge(frame, adaptive: reply["adaptiveFrames"] as? Bool == true, on: ws)
                    }
                    // holdFrame updates liveFrame, so capture the outgoing session first.
                    if let next = reply["target"] as? String, next != self.target {
                        self.rememberScreen()
                    }
                    if self.holdFrame(text, reply: reply) {
                        self.receive(on: ws)
                        return
                    }
                    self.updateExpiry(reply)
                    let sessionID = reply["session"] as? String
                    if self.screen == nil {
                        self.retiringSocket?.cancel()
                        self.retiringSocket = nil
                        self.supportsHandover = reply["handover"] as? Bool == true
                        if let id = reply["connectionID"] as? String, id.utf8.count == 12,
                           id.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) {
                            self.connectionID = id
                            self.trace("已连接")
                        }
                        if let pin = self.current?.pin {
                            self.recovered(on: pin)
                            if self.computers.contains(where: { $0.pin == pin }) { self.lastConnected[pin] = Date() }
                        }
                        self.missingSession = reply["missingSession"] as? Bool == true ||
                            (self.expectedSession != nil && self.expectedSession != sessionID)
                    }
                    if self.missingSession, let requested = self.requested,
                       requested == reply["target"] as? String, let sessionID,
                       self.requestedSession == nil || self.requestedSession == sessionID {
                        self.missingSession = false
                    }
                    let rememberedPin = self.current.flatMap { record in self.computers.contains { $0.pin == record.pin } ? record.pin : nil }
                    if !self.missingSession, let session = sessionID {
                        self.rememberPane(session, on: rememberedPin)
                    }
                    if !self.missingSession, let session = sessionID, let pin = rememberedPin {
                        let key = "lastPane." + pin
                        let previous = UserDefaults.standard.string(forKey: key)
                        if self.screen == nil { self.restoredPane = previous == session }
                        if previous != session { UserDefaults.standard.set(session, forKey: key) }
                    }
                    self.rememberEndpoint(reply)
                    if self.handover != nil { self.finishHandover() }
                    self.reconnectMode = .selected
                    if let items = reply["panes"] as? [[String: String]], let id = reply["target"] as? String {
                        self.panes = items.compactMap { row in
                            guard let key = row["id"], let name = row["name"] else { return nil }
                            return Pane(session: row["session"] ?? key, state: row["state"] ?? "idle", unread: row["unread"] == "1", id: key, name: name,
                                        window: row["window"] ?? "", windowID: row["windowID"] ?? "",
                                        project: row["project"] ?? "", projectID: row["projectID"] ?? "", launchFolder: row["launchFolder"],
                                        occupiedByOther: row["inputState"] == "busy", inputStatus: Pane.ownership(row))
                        }
                        if let card = self.peek, id != self.target || !self.panes.contains(where: {
                            $0.id == card.pane.id && $0.session == card.pane.session
                        }) { self.endPeek() }
                        if !self.photoHistory.isEmpty {
                            let live = Set(self.panes.map(\.session))
                            if self.photoHistory.contains(where: { !live.contains($0.key.pane) }) {
                                self.photoHistory.removeAll { !live.contains($0.key.pane) }
                            }
                        }
                        if !self.visitedOrder.isEmpty {
                            let live = Set(self.panes.map(\.session))
                            self.visitedOrder.removeAll { !live.contains($0) }
                            self.visitedScreens = self.visitedScreens.filter { live.contains($0.key) }
                        }
                        self.updateBackground(reply["backgroundSessions"] as? [[String: String]] ?? [])
                        self.updateWindows(reply["windows"] as? [[String: String]] ?? [])
                        self.updateCodexProfiles(reply["codexProfiles"] as? [[String: Any]] ?? [])
                        self.projects = (reply["projects"] as? [[String: String]] ?? []).compactMap { row in
                            guard let key = row["id"], let path = row["name"] else { return nil }
                            return Project(id: key, name: path)
                        }
                        if self.target != id || self.screen == nil {
                            self.resetHistory()
                            self.switchReading(to: reply["session"] as? String, id: id)
                            self.lastTyped = nil
                            self.typingTicket = nil
                            self.keystrokes.removeAll()
                            self.pendingReturn?.cancel()
                            self.showDelivery("")
                            self.target = id
                        }
                        let previousKey = self.draftKey
                        if !self.missingSession { self.loadDraft(session: sessionID, target: id) }
                        let detected = InputProgram.detect(reply["inputProgram"] as? String, screen: text,
                                                           cursor: reply["cursor"] as? Int)
                        let program = detected ?? (previousKey == self.draftKey ? self.inputProgram : .shell)
                        if program != self.inputProgram { self.inputProgram = program }
                        if self.requested == id || !self.panes.contains(where: { $0.id == self.requested }) {
                            if self.switching { self.commandStarted = nil }
                            self.switching = false
                            self.requested = nil
                            self.requestedSession = nil
                        }
                    }
                    self.updateEvents(reply["events"] as? [[String: String]] ?? [])
                    if self.screen == nil { self.attempts = 0; self.ping(ws) }
                    self.canReadHistory = !self.missingSession && reply["scrollback"] as? Bool == true
                    self.recordScreen(text, session: sessionID, alternate: reply["altScreen"] as? String,
                                      wheel: reply["wheelEnabled"] as? Bool == true)
                    self.colors = reply["colors"] as? [[Int]] ?? []
                    self.cursor = reply["cursor"] as? Int
                    self.previousPin = nil
                    if self.reconnectPreview != nil { self.retainPreview(nil) }
                    if self.screen == nil { self.restorePosition(text, session: sessionID) }
                    self.screen = text
                    self.reconcilePhotos()
                    if let project = self.pendingProject, self.current?.pin == project.pin {
                        self.pendingProject = nil
                        self.projectFilter = project
                    }
                    if let frozen = self.frozen, frozen != text { self.newOutput = true }
                    self.waitingForTerminal = self.missingSession || reply["waiting"] as? Bool == true
                    self.canLocate = reply["canLocate"] as? Bool == true
                    self.temporaryReadOnly = reply["temporaryReadOnly"] as? Bool == true
                    self.updateInputState(self.missingSession ? [:] : reply)
                    self.controlPaused = reply["paused"] as? Bool == true
                    self.issue = nil
                    self.remoteControl = !self.waitingForTerminal && reply["control"] as? Bool == true
                    self.supportsReceipts = reply["photoReceipts"] as? Bool == true
                    self.acceptsPhotos = reply["images"] as? Bool == true
                    if let pane = self.locateAfterSelection, !self.switching {
                        self.locateAfterSelection = nil
                        if self.target == pane.id, self.control, self.canLocate,
                           self.panes.contains(where: { $0.id == pane.id && $0.session == pane.session }) {
                            self.locate()
                        } else {
                            self.error = "终端或权限已变化，未在电脑上定位"
                        }
                    }
                    if self.uploadingPhotos && (!self.control || self.inputBusy || !self.acceptsPhotos) {
                        self.pauseAfterPhoto = true
                    }
                    let claiming = self.handoff != nil && self.handoff?.action == self.inputAction
                    if !self.control || (self.inputBusy && !claiming) {
                        self.keystrokes.removeAll()
                        self.pendingReturn?.cancel()
                    }
                    if let text = self.pendingText, !self.control || text.target != self.target {
                        self.pendingText?.interrupted = true
                    }
                }
                if let ok = reply["accepted"] as? Bool {
                    self.recordCodexLaunch(reply)
                    if self.handoff != nil {
                        self.completeHandoff(ok)
                        self.receive(on: ws)
                        return
                    }
                    if ok, let result = reply["backgroundResult"] as? String {
                        if result == "preview", let id = reply["project"] as? String,
                           let text = reply["preview"] as? String, self.allowsBackground("preview", id),
                           self.suspension == nil {
                            self.backgroundPreview = BackgroundPreview(id: id, text: text)
                        } else if result != "preview" {
                            let notice = result == "extend" ? "已续时 2 小时" : (result == "attach" ? "已接管后台终端" : "已请求结束终端")
                            self.warnMenu(notice)
                            self.showDelivery(notice, temporary: true)
                        }
                    }
                    let changedLine = ok && reply["inputRevision"] != nil && self.returnRetry != nil
                    if ok, let revision = reply["inputRevision"] as? String {
                        if revision.isEmpty { self.finishPhotoInput() }
                        self.inputState = revision.isEmpty ? .idle : .mine
                        self.inputAction = revision.isEmpty ? nil :
                            InputAction(take: false, revision: revision, target: self.target)
                    }
                    let returnRejected = self.awaitingReturn && !ok
                    if var text = self.pendingText {
                        self.pendingText = nil
                        if ok && text.execute { self.recordStage(.entered, for: text) }
                        text.ticket = reply["inputTicket"] as? String
                        if ok {
                            if !text.execute {
                                self.finishSubmission(text)
                                self.showDelivery("文字已输入", temporary: true)
                            } else if text.interrupted || text.key != self.draftKey {
                                self.markUncertain(text)
                                self.showDelivery("文字已输入，未发送回车。草稿已保留，请核对终端。")
                            } else {
                                self.showDelivery("已输入，正在发送回车…")
                                self.awaitingSubmission = text
                                self.awaitingReturn = true
                                self.returnAfterText(on: ws, to: text.target, ticket: reply["inputTicket"] as? String)
                                self.receive(on: ws)
                                return
                            }
                        } else {
                            self.rejectText(text)
                            self.showDelivery("")
                        }
                    } else if self.awaitingReturn {
                        if ok, let item = self.awaitingSubmission { self.finishSubmission(item) }
                        else {
                            self.markUncertain(self.awaitingSubmission)
                            if reply["staleInput"] as? Bool != true && reply["inputBusy"] as? Bool != true,
                               self.awaitingSubmission?.key == self.draftKey {
                                self.returnRetry = self.awaitingSubmission
                            }
                        }
                        self.awaitingSubmission = nil
                        self.awaitingReturn = false
                        self.showDelivery(ok ? "已发送回车" : "", temporary: true)
                    }
                    self.commandStarted = nil
                    if ok, reply["presetSent"] as? Bool == true {
                        self.showDelivery("快捷命令已发送", temporary: true)
                    }
                    if ok, reply["located"] as? Bool == true {
                        self.showDelivery("已在电脑上定位", temporary: true)
                    }
                    if let destination = self.typingTarget {
                        self.typingTicket = ok && destination == self.target ? reply["inputTicket"] as? String : nil
                        if !ok || !self.control || destination != self.target { self.keystrokes.removeAll() }
                        self.typingTarget = nil
                    }
                    self.sending = false
                    if ok, let created = reply["created"] as? String {
                        if created != self.target {
                            // The next frame confirms the newly created session.
                            self.switching = true
                            self.requested = created
                            self.requestedSession = nil
                            self.commandStarted = .now
                        } else if self.missingSession {
                            // A frame may precede its creation receipt. Request a fresh
                            // selection frame, never a second launch or a guessed session.
                            self.select(created)
                        }
                    }
                    if self.sendingImage, let key = self.photoKey, var batch = self.batches[key] {
                        if ok {
                            self.rememberPhoto(batch.remaining[0], id: batch.tokens[batch.completed], key: key)
                            batch.remaining.removeFirst()
                            self.batches[key] = batch.remaining.isEmpty ? nil : batch
                            if !batch.remaining.isEmpty && !self.pauseAfterPhoto {
                                self.sendNextPhoto()
                                self.receive(on: ws)
                                return
                            }
                        }
                        self.photoKey = nil
                        let message: String
                        if !ok {
                            message = "第 \(batch.completed + 1) 张未被接受，后续图片未发送"
                        } else if batch.remaining.isEmpty {
                            message = "已确认全部 \(batch.total) 张图片，请核对终端后再回车"
                        } else if self.cancelAfterPhoto {
                            self.discardRecovery(batch.id)
                            message = "已取消剩余 \(batch.remaining.count) 张图片"
                        } else {
                            message = "已暂停 · 剩余 \(batch.remaining.count) 张"
                        }
                        self.showDelivery(message, temporary: true)
                    }
                    self.sentImage = self.sendingImage && ok && !self.cancelAfterPhoto && self.currentBatch == nil
                    self.sendingImage = false
                    if returnRejected {
                        self.error = "文字已输入，回车未被接受，草稿已保留，请先核对终端"
                    } else {
                        self.error = ok ? "" : (reply["reason"] as? String ?? "输入未被接受，请检查电脑端授权")
                    }
                    if changedLine { self.invalidateRetry() }
                    self.flushKeystrokes()
                }
                self.receive(on: ws)
            }
        }
    }

    struct History {
        var rows: [String]
        var commands: [Int]
        var before: String
        var limited = false
        let revision = UUID()
        var generation = UUID()
        let text: String
        init(rows: [String], commands: [Int], before: String) {
            self.rows = rows
            self.commands = Array(Set(commands.filter { rows.indices.contains($0) })).sorted()
            self.before = before
            text = rows.joined(separator: "\n")
        }

        func output(after mark: Int) -> String {
            guard commands.contains(mark) else { return "" }
            let end = commands.first(where: { $0 > mark }) ?? rows.count
            return rows[(mark + 1)..<end].joined(separator: "\n").trimmingCharacters(in: .newlines)
        }
    }
    @Published private(set) var canReadHistory = false {
        didSet {
            if !canReadHistory { clearScreens() }
            if !canReadHistory && (inlineHistory || history != nil || loadingHistory) {
                resetHistory()
            }
        }
    }
    @Published private(set) var inlineHistory = false
    @Published private(set) var history: History?
    @Published private(set) var historyError = ""
    @Published private(set) var loadingHistory = false
    private var historyTicket: String?
    private var replacingHistory = false
    private var historyTimeout: Task<Void, Never>?

    // Older desktops do not label alternate buffers. Keep a bounded, volatile
    // sample for those peers too, but only offer it after an alternate reply.
    private var screenScope: (target: String, session: String, alternate: String?)?
    private var samples: [String] = []
    private var sampledAt: ContinuousClock.Instant?
    private var wheelEnabled = false
    private(set) var mouseScope: String?
    private var pendingClick: (ticket: String, origin: MenuContext)?
    private var clickTimeout: Task<Void, Never>?

    // Remote wheel mode still shows live application output. Never click
    // through locally frozen text, scrollback pages or recorded frames.
    func click(_ hit: TerminalSurface.Surface.MouseHit, scope: String, origin: MenuContext) {
        guard control, !inputBusy, !sending, !switching, !missingSession,
              !loadingHistory, returnBudget == 0, pendingClick == nil,
              frozen == nil || remoteScrolling, replay.isEmpty, history == nil,
              origin == menuContext, let session = origin.session,
              mouseScope == scope, let ws = socket else { return }
        guard !scope.isEmpty else {
            warnMenu("请在电脑端右键菜单开启「向此终端程序转发鼠标点击」")
            return
        }
        let ticket = UUID().uuidString
        pendingClick = (ticket, origin)
        let digest = SHA256.hash(data: Data(hit.line.utf8)).map { String(format: "%02x", $0) }.joined()
        send(["click": ticket, "target": target, "session": session, "mouseScope": scope,
              "row": hit.row, "offset": hit.offset, "rowHash": digest], on: ws)
        clickTimeout = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(5)) } catch { return }
            self?.finishClick(ticket, accepted: nil)
        }
    }

    private func finishClick(_ ticket: String, accepted: Bool?) {
        guard let pendingClick, pendingClick.ticket == ticket else { return }
        self.pendingClick = nil
        clickTimeout?.cancel()
        guard pendingClick.origin == menuContext else { return }
        if accepted == true {
            if remoteScrolling && !loadingHistory { frozen = nil }
            UISelectionFeedbackGenerator().selectionChanged()
        } else {
            warnMenu(accepted == nil ? "点击未确认，请先检查终端" : "画面或权限已变化，点击未转发")
        }
    }

    @Published private(set) var replay: [String] = []
    @Published private(set) var replayIndex = 0
    @Published private(set) var remoteScrolling = false
    // Count only acknowledged wheel requests. Never send End or other keys
    // to a program that may have switched modes during a gesture.
    private var wheelDepth = 0
    private var wheelUp = false
    private var reverseAfterAck = false
    private var pendingDragUp: Bool?

    func cancelDragWheel() { pendingDragUp = nil }

    func dragWheel(up: Bool) {
        guard canScrollApplication else { return }
        if remoteScrolling && loadingHistory {
            // Coalesce travel while waiting. Release cancels only the
            // gesture, leaving explicit return-to-bottom requests intact.
            returnBudget = 0
            reverseAfterAck = false
            pendingDragUp = up
        } else if up {
            readEarlier()
        } else {
            readNewer()
        }
    }

    // Keep only the last direction while one wheel request is in flight.
    // Never replay a backlog after a direction change or connection delay.
    private func deferWheel(up: Bool) -> Bool {
        cancelDragWheel()
        guard remoteScrolling else { return false }
        returnBudget = 0
        guard loadingHistory else { return false }
        reverseAfterAck = canScrollApplication && up != wheelUp
        return true
    }

    private var returnBudget = 0
    var canScrollApplication: Bool {
        wheelEnabled && control && !inputBusy && !sending && !switching && canReadHistory &&
        !missingSession && screenScope?.target == target && !(screenScope?.alternate ?? "").isEmpty
    }

    private func clearScreens() {
        screenScope = nil
        samples = []
        sampledAt = nil
        wheelEnabled = false
        if remoteScrolling || !replay.isEmpty { resetHistory() }
    }

    private func recordScreen(_ text: String, session: String?, alternate: String?, wheel: Bool) {
        guard canReadHistory, let session, !target.isEmpty else { clearScreens(); return }
        if screenScope?.target != target || screenScope?.session != session || screenScope?.alternate != alternate {
            // A permission reset already discarded the old request. The first
            // frame after reauthorization establishes the scope for the new one.
            let replacingScope = screenScope != nil
            clearScreens()
            if replacingScope && loadingHistory { resetHistory() }
            screenScope = (target, session, alternate)
        }
        wheelEnabled = wheel
        guard alternate != "", samples.last != text, text.utf8.count <= 128 * 1024 else { return }
        let now = ContinuousClock.now
        if let sampledAt, now - sampledAt < .seconds(1) { return }
        sampledAt = now
        samples.append(text)
        while samples.count > 60 || samples.reduce(0, { $0 + $1.utf8.count }) > 1024 * 1024 {
            samples.removeFirst()
        }
    }

    func readNewer() {
        if deferWheel(up: false) { return }
        guard inlineHistory, !loadingHistory, !switching else { return }
        if remoteScrolling {
            if canScrollApplication && wheelDepth > 0 { scrollApplication(up: false) }
            else { frozen = nil }
        } else if replayIndex + 1 < replay.count - 1 {
            replayIndex += 1
        } else {
            frozen = nil
        }
    }

    func returnToBottom() {
        cancelDragWheel()
        guard remoteScrolling, canScrollApplication, historyError.isEmpty,
              wheelDepth > 0 || loadingHistory else { frozen = nil; return }
        // A TUI acknowledges delivery, not the actual distance scrolled.
        // Bound automatic input and allow a second tap to cancel immediately.
        if returnBudget > 0 { frozen = nil; return }
        reverseAfterAck = false
        returnBudget = 12
        if !loadingHistory { scrollApplication(up: false) }
    }

    private func scrollApplication(up: Bool) {
        guard inlineHistory, !loadingHistory, canScrollApplication,
              let scope = screenScope, let token = scope.alternate, let ws = socket else {
            returnBudget = 0
            return
        }
        let ticket = UUID().uuidString
        if !remoteScrolling { remoteScrolling = true }
        wheelUp = up
        beginHistoryRequest(ticket)
        send(["history": ticket, "wheel": up ? "up" : "down", "altScreen": token,
              "target": target, "session": scope.session], on: ws)
    }

    func readEarlier() {
        if deferWheel(up: true) { return }
        guard canReadHistory, !loadingHistory, let current = screen,
              !switching, !missingSession, socket != nil, suspension == nil else { return }
        if !replay.isEmpty {
            replayIndex = max(0, replayIndex - 1)
            return
        }
        if remoteScrolling || (canScrollApplication && history == nil) {
            guard canScrollApplication else { historyError = "当前无法滚动电脑"; return }
            if frozen == nil { frozen = current }
            inlineHistory = true
            scrollApplication(up: true)
            return
        }
        let refresh = !inlineHistory || !historyError.isEmpty
        if !inlineHistory { resetHistory() }
        loadHistory(refresh: refresh)
        guard loadingHistory else { return }
        if frozen == nil { frozen = current }
        inlineHistory = true
    }

    func resetHistory() {
        if !replay.isEmpty { replay = []; replayIndex = 0 }
        if remoteScrolling { remoteScrolling = false }
        wheelDepth = 0
        cancelDragWheel()
        reverseAfterAck = false
        returnBudget = 0
        if inlineHistory { inlineHistory = false }
        historyTimeout?.cancel()
        historyTicket = nil
        history = nil
        historyError = ""
        loadingHistory = false
    }

    func loadHistory(refresh: Bool = false) {
        guard !remoteScrolling, replay.isEmpty, suspension == nil, let ws = socket, canReadHistory, !loadingHistory, !switching, !missingSession,
              refresh || history?.before != "", let session = panes.first(where: { $0.id == target })?.session else { return }
        let ticket = UUID().uuidString
        replacingHistory = refresh
        beginHistoryRequest(ticket)
        send(["history": ticket, "target": target, "session": session, "before": refresh ? "" : (history?.before ?? "")], on: ws)
    }

    private func beginHistoryRequest(_ ticket: String) {
        historyTicket = ticket
        historyError = ""
        loadingHistory = true
        historyTimeout = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(8)) } catch { return }
            self?.receiveHistory(["error": "busy"], ticket: ticket)
        }
    }

    private func receiveHistory(_ reply: [String: Any], ticket: String) {
        guard historyTicket == ticket, canReadHistory else { return }
        historyTimeout?.cancel()
        historyTicket = nil
        loadingHistory = false
        if remoteScrolling {
            let drag = pendingDragUp
            cancelDragWheel()
            let reverse = reverseAfterAck
            reverseAfterAck = false
            guard reply["scrolled"] as? Bool == true else {
                returnBudget = 0
                historyError = "滚动未确认，请稍后重试"
                return
            }
            wheelDepth = max(0, wheelDepth + (wheelUp ? 1 : -1))
            if let drag, (drag || wheelDepth > 0), canScrollApplication { scrollApplication(up: drag) }
            else if reverse && canScrollApplication { scrollApplication(up: !wheelUp) }
            else if wheelDepth == 0 { frozen = nil }
            else if returnBudget > 0 {
                if !wheelUp { returnBudget -= 1 }
                if returnBudget > 0 { scrollApplication(up: false) }
            }
            return
        }
        guard let rows = reply["rows"] as? [String], let before = reply["before"] as? String else {
            switch reply["error"] as? String {
            case "alternate":
                guard inlineHistory, let frozen else {
                    historyError = "全屏程序请在终端顶部下拉，查看已接收的画面"
                    return
                }
                replay = samples
                if replay.last != frozen { replay.append(frozen) }
                replayIndex = max(0, replay.count - 2)
            case "busy": historyError = history == nil ? "电脑忙或网络超时，请重试" : "电脑忙或网络超时，仍显示上次内容，请重试"
            case "size": historyError = "画面过大，请缩小电脑端终端窗口"
            default: historyError = "历史或权限已变化，请刷新"
            }
            return
        }
        let old = replacingHistory ? nil : history
        let commands = (reply["commands"] as? [Int] ?? []).filter { rows.indices.contains($0) }
        var page = History(rows: rows + (old?.rows ?? []),
                           commands: commands + (old?.commands ?? []).map { $0 + rows.count }, before: before)
        if let old { page.generation = old.generation }
        let bytes = page.text.utf8.count
        if page.rows.count > 2000 || bytes > 1024 * 1024 {
            // Retain the newest complete lines, including the part of the
            // last page that still fits. Account for the joining newlines.
            var remaining = 1024 * 1024
            var count = 0
            for row in page.rows.reversed().prefix(2000) {
                remaining -= row.utf8.count + (count == 0 ? 0 : 1)
                if remaining < 0 { break }
                count += 1
            }
            let skip = page.rows.count - count
            let generation = page.generation
            page = History(rows: Array(page.rows.suffix(count)),
                           commands: page.commands.filter { $0 >= skip }.map { $0 - skip }, before: "")
            page.generation = generation
            page.limited = true
        } else if page.rows.count == 2000 || bytes == 1024 * 1024 {
            page.limited = !before.isEmpty
            page.before = ""
        }
        history = page
    }

    private func send(_ values: [String: Any], on ws: NWConnection) {
        guard let data = try? JSONSerialization.data(withJSONObject: values) else {
            disconnect("消息编码失败")
            return
        }
        transmit(data, on: ws, binary: false)
    }

    func pasteSelection(_ images: [Data], from origin: ComposerContext, queued: (() -> Void)? = nil) {
        guard acceptsSelection(origin) else { return }
        // A fresh selection on a blank prompt starts a new set, even if an
        // earlier receipt was never echoed before the line was cleared.
        if let screen, let cursor, !remoteScrolling, frozen == nil,
           TerminalSurface.Surface.composerMarkers(in: screen, cursor: cursor)?.ranges.isEmpty == true {
            finishPhotoInput()
        }
        sendPhotos(images, to: origin.menu.target, key: origin.key, queued: queued)
    }

    func sendPhotos(_ images: [Data], to destination: String, key: DraftKey, oneOnly: Bool = false,
                    queued: (() -> Void)? = nil) {
        guard suspension == nil, !sending, key == composerDestination, destination == target, frozen == nil, !inputBlocked, acceptsPhotos,
              target.utf8.count == 24, !images.isEmpty, images.count <= 6 else {
            error = "目标或权限已变化，请重新检查图片"
            return
        }
        if inputBusy {
            claimInput { $0.sendPhotos(images, to: destination, key: key, oneOnly: oneOnly, queued: queued) }
            return
        }
        if let old = batches[key] {
            guard old.remaining == images else { error = "请先处理此终端未确认的图片"; return }
        } else {
            let bytes = batches.values.flatMap(\.remaining).reduce(0) { $0 + $1.count }
            guard batches.count < 12, images.reduce(bytes, { $0 + $1.count }) <= 32 * 1024 * 1024 else {
                error = "图片暂存已满，请先在草稿箱清理"
                return
            }
            batches[key] = PhotoBatch(title: destinationLabel, total: images.count, remaining: images)
        }
        cancelAfterPhoto = false
        pauseAfterPhoto = oneOnly
        photoKey = key
        photoTarget = destination
        sentImage = false
        error = ""
        queued?()
        sendNextPhoto()
    }

    private func sendNextPhoto() {
        guard let key = photoKey, let batch = batches[key], let jpeg = batch.remaining.first,
              key == draftKey, target == photoTarget, let ws = socket, control,
              !waitingForTerminal, !inputBusy, acceptsPhotos, frozen == nil, !switching else {
            photoKey = nil
            sending = false
            sendingImage = false
            commandStarted = nil
            error = "图片队列已暂停，请核对原终端后手动继续"
            return
        }
        sendingImage = true
        sending = true
        commandStarted = .now
        showDelivery("已确认 \(batch.completed)/\(batch.total) · 正在发送第 \(batch.completed + 1) 张")
        var packet = Data(target.utf8)
        if supportsReceipts {
            packet.append(contentsOf: "STI1".utf8)
            var token = batch.tokens[batch.completed].uuid
            withUnsafeBytes(of: &token) { packet.append(contentsOf: $0) }
        }
        packet.append(jpeg)
        transmit(packet, on: ws, binary: true)
    }

    private func transmit(_ data: Data, on ws: NWConnection, binary: Bool) {
        txBytes += data.count
        let metadata = NWProtocolWebSocket.Metadata(opcode: binary ? .binary : .text)
        let context = NWConnection.ContentContext(identifier: "terminal", metadata: [metadata])
        ws.send(content: data, contentContext: context, isComplete: true,
                completion: .contentProcessed { [weak self, weak ws] error in
            guard error != nil else { return }
            Task { @MainActor in
                guard let self, let ws, self.socket === ws else { return }
                self.lost("发送中断，请检查电脑端状态")
            }
        })
    }

    // Only one outstanding write. Never replay buffered keys on a new connection.
    func type(_ value: String, to destination: String) {
        guard !value.isEmpty else { return }
        if value.count > 300 || value.contains(where: { $0.isNewline }) {
            guard destination == target, control, frozen == nil, !switching, let key = draftKey else {
                error = "目标或权限已变化，未粘贴"
                return
            }
            guard value.utf8.count <= 32768 else {
                error = "请分段粘贴，每次最多 32 KB"
                return
            }
            guard value.contains(where: { !$0.isNewline }) else {
                error = "未发送空行。如需执行，请按回车键"
                return
            }
            guard draft.isEmpty, !sending, !inputBlocked else {
                if pastes[key] == nil && pastes.count < 16 {
                    pastes[key] = PasteItem(title: destinationLabel, text: value)
                    error = "粘贴内容已暂存，未发送。请在原终端取回"
                } else {
                    error = "此终端已有暂存或暂存已满，请在草稿箱处理后重新粘贴"
                }
                return
            }
            draft = value
            submit(execute: false)
            return
        }
        let paste = value.contains(where: { $0.isNewline }) || value.unicodeScalars.count > 1024
        enqueue([paste ? "paste" : "text": value], to: destination)
    }

    // Never accumulate automatic repeats behind a slow network acknowledgement.
    func cursorKey(_ key: ShortcutKey, origin: MenuContext, automatic: Bool) -> Bool {
        guard connected, control, !switching, !missingSession, !waitingForTerminal,
              !inputBlocked, frozen == nil, origin == menuContext, !target.isEmpty,
              !sending || (streaming && !automatic),
              !automatic || keystrokes.isEmpty else { return false }
        typeKey(key.rawValue, to: origin.target)
        return true
    }

    func typeKey(_ name: String, to destination: String) {
        enqueue(["key": name], to: destination)
    }

    private func enqueue(_ value: [String: String], to destination: String) {
        guard frozen == nil else { return }
        guard control, !inputBlocked, !switching, destination == target, !destination.isEmpty,
              !sending || typingTarget == destination else { return }
        guard keystrokes.count < 256, (value.values.first?.utf8.count ?? 0) <= 32768 else {
            keystrokes.removeAll()
            error = "输入过快或过长，请检查终端"
            return
        }
        keystrokes.append(value)
        flushKeystrokes()
    }

    private func flushKeystrokes() {
        guard frozen == nil else { return }
        guard !sending, !switching, !inputBlocked, control, let ws = socket, !keystrokes.isEmpty else { return }
        if inputBusy {
            typingTarget = target
            claimInput { $0.flushKeystrokes() }
            return
        }
        var values = keystrokes.removeFirst()
        values["target"] = target
        typingTarget = target
        commandStarted = .now
        sending = true
        if values["key"] == "return", let lastTyped, lastTyped.duration(to: .now) < .milliseconds(150) {
            returnAfterText(on: ws, to: target, ticket: typingTicket)
        } else {
            send(values, on: ws)
        }
        lastTyped = values["key"] == nil ? .now : nil
    }

    func key(_ name: String) {
        guard frozen == nil else { return }
        guard let ws = socket, control, !inputBlocked, !sending, !switching, !target.isEmpty else { return }
        if inputBusy {
            claimInput { $0.key(name) }
            return
        }
        commandStarted = .now
        sending = true
        send(["key": name, "target": target], on: ws)
    }

    // Keep the operation busy across both acknowledgements. An immediate
    // Return can be interpreted as part of a paste burst by terminal apps.
    private func returnAfterText(on ws: NWConnection, to destination: String, ticket: String? = nil) {
        pendingReturn = Task { [weak self, weak ws] in
            try? await Task.sleep(for: .milliseconds(150))
            guard let self, let ws, self.socket === ws else { return }
            self.pendingReturn = nil
            guard !Task.isCancelled, self.frozen == nil, self.control, !self.inputBusy, self.target == destination, !self.switching,
                  self.awaitingSubmission == nil || self.awaitingSubmission?.key == self.draftKey,
                  self.awaitingSubmission.map(self.prepareReturn) ?? true else {
                self.commandStarted = nil
                self.sending = false
                self.typingTarget = nil
                self.keystrokes.removeAll()
                self.awaitingReturn = false
                self.markUncertain(self.awaitingSubmission)
                if !self.inputBusy, self.awaitingSubmission?.key == self.draftKey {
                    self.returnRetry = self.awaitingSubmission
                }
                self.awaitingSubmission = nil
                self.showDelivery("")
                self.error = "文字已输入，未发送回车，请先核对终端"
                return
            }
            self.commandStarted = .now
            var message = ["key": "return", "target": destination]
            message["afterText"] = ticket
            self.send(message, on: ws)
        }
    }

    func submitMenu(_ content: String, to key: DraftKey?, revision: Int, execute: Bool, retry: Bool) {
        guard revision == draftRevision, let key, key == composerDestination, !content.isEmpty, content == draft,
              retry == canRetryReturn else { return }
        submit(execute: execute)
    }

    func submit(execute: Bool = true) {
        submit(execute: execute, confirmed: false)
    }

    private func submit(execute: Bool, confirmed: Bool) {
        guard frozen == nil else { return }
        guard let ws = socket, control, !inputBlocked, !sending, !switching, !target.isEmpty else { return }
        guard !draft.isEmpty else {
            if execute { key("return") }
            return
        }
        guard draft.utf8.count <= 32768 else { error = "文字太长，请分段发送（每次最多 32 KB）"; return }
        guard let key = draftKey else { return }
        let wasUncertain = isUncertain(draft, key)
        if !confirmed, wasUncertain || draft.contains(where: { $0.isNewline }) || draft.count > 300 {
            resendRequest = ResendRequest(revision: draftRevision, key: key, destination: target, content: draft, execute: execute,
                                          returnTicket: execute && canRetryReturn ? returnRetry?.ticket : nil, uncertain: wasUncertain)
            return
        }
        if inputBusy {
            let revision = draftRevision
            claimInput { link in
                guard link.draftKey == key, link.draftRevision == revision else {
                    link.error = "草稿已变化，未发送"
                    return
                }
                link.submit(execute: execute, confirmed: confirmed)
            }
            return
        }
        returnRetry = nil
        let paste = draft.contains(where: { $0.isNewline }) || draft.unicodeScalars.count > 1024
        let values = [(paste ? "paste" : "text"): draft, "target": target]
        let item = Submission(target: target, key: key, execute: execute, content: draft, wasUncertain: wasUncertain)
        // Commit the marker with the existing draft before any bytes leave the phone.
        markUncertain(item)
        recordStage(execute ? .text : .input, for: item)
        if key.persistent && autosaveDrafts {
            if failedDrafts[key] != nil {
                if !wasUncertain { uncertainInputs[key]?.remove(fingerprint(draft)) }
                error = "无法保存发送状态，文字尚未发送。请解锁或检查本机存储后重试。"
                return
            }
        }
        commandStarted = .now
        sending = true
        error = ""
        showDelivery("正在发送文字…")
        pendingText = item
        unconfirmed = item
        send(values, on: ws)
    }

    private func retryRouteChanged(reachable: Bool) {
        guard autoRetry, !connected, retryAt != nil else { return }
        if !reachable {
            waitingForRoute = true
        } else if waitingForRoute {
            discover(reconnectMode)
        }
    }

    private func lost(_ reason: String, cause: DisconnectCause = .transport, retryable: Bool = true, automatic: Bool = false) {
        if case .parked = suspension, retryable {
            closeForBackground()
            return
        }
        let returning = suspension != nil
        record(cause)
        let again = retryable && autoRetry && !sending
        let safe = !automatic && !sendingImage && [.transport, .network, .route, .timeout].contains(cause)
        let previous = handover?.previous
        let preview = again && safe ? (frozen ?? screen) : nil
        let preservePreview = again && !automatic && reconnectPreview != nil &&
            (safe || cause == .service) && !sendingImage
        disconnect(reason, retainExpiry: again, preservePreview: preservePreview)
        if let preview { retainPreview(preview) }
        guard again else { return }
        if !automatic, let previous, let record = saved, record.routes.contains(previous),
           let original = record.moved(to: previous) {
            start(original, savedConnection: true)
            routeReason = "交接中断，已尝试恢复原线路"
            trace(routeReason)
            return
        }
        reconnectMode = automatic ? .automatic : .selected
        autoRetry = true
        attempts = min(5, attempts + 1)
        let fastFallback = preview != nil && attempts == 1 && saved?.preferredRoute == nil && (saved?.routes.count ?? 0) > 1
        let delay = returning || cause == .route || fastFallback ? 0 : min(30, 1 << attempts)
        waitingForRoute = cause == .network && attempts == 1
        retryAt = Date().addingTimeInterval(TimeInterval(delay))
        // During backoff, recover promptly when a disconnected route comes back.
        let monitor = NWPathMonitor()
        pathMonitor = monitor
        monitor.pathUpdateHandler = { [weak self, weak monitor] path in
            Task { @MainActor in
                guard let self, let monitor, self.pathMonitor === monitor else { return }
                self.retryRouteChanged(reachable: path.status == .satisfied)
            }
        }
        monitor.start(queue: .main)
        retry = Task {
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled, !connected else { return }
            discover(automatic ? .automatic : .selected)
        }
    }

    func disconnect(_ reason: String = "已断开连接", retainExpiry: Bool = false, keepReading: Bool = false, preservePreview: Bool = false) {
        mouseScope = nil
        pendingClick = nil
        clickTimeout?.cancel()
        inputProgram = .shell
        inputOverrides.removeAll()
        temporaryOverrides.removeAll()
        let pausedAt: ContinuousClock.Instant
        if case .parked(let since) = suspension { pausedAt = since } else { pausedAt = .now }
        clearSuspension()
        parkedPreview = nil
        if !retainExpiry { UserDefaults.standard.removeObject(forKey: Self.positionKey) }
        if !preservePreview { retainPreview(nil) }
        relayHops = []
        desktopPath = ""
        heartbeats = RouteWindow()
        cancelCheck()
        cancelRouteTests()
        routeTimes = [:]
        if let current, screen != nil, computers.contains(where: { $0.pin == current.pin }),
           let counts = summary(for: current) {
            updateSummary(current.pin, counts: counts)
        }
        draftRevision &+= 1
        endPeek()
        clearPresets()
        presetAccess = nil
        supportsPeek = false
        visitedOrder.removeAll()
        visitedScreens.removeAll()
        if !retainExpiry { photoHistory.removeAll() }
        photoKey = nil
        clearRecovery()
        if connectionID != nil { trace("连接结束"); connectionID = nil }
        if (keepReading || retainExpiry), draftKey?.persistent == true { saveReading(since: pausedAt) }
        else { bookmarks.removeAll { $0.key.computer == draftComputer } }
        if !retainExpiry { pendingProject = nil }
        projectFilter = nil
        resetHistory()
        canReadHistory = false
        issue = nil
        if !retainExpiry { clearExpiry() }
        flushDraft()
        stopDiscovery()
        if let current { online[current.pin] = nil }
        pathMonitor?.cancel()
        pathMonitor = nil
        waitingForRoute = false
        pathChanged?.cancel()
        pathChanged = nil
        retryAt = nil
        autoRetry = false
        resumeOnActive = nil
        reconnectMode = .selected
        current = nil
        pendingReturn?.cancel()
        pendingReturn = nil
        let outstanding = sending && (pendingText != nil || awaitingSubmission != nil)
        markUncertain(pendingText ?? awaitingSubmission)
        resendRequest = nil
        handoff = nil
        inputBusy = false
        inputOwner = ""
        takeIn = 0
        resumeIn = 0
        inputState = .idle
        inputAction = nil
        returnRetry = nil
        pendingText = nil
        awaitingSubmission = nil
        commandStarted = nil
        retry?.cancel()
        retry = nil
        heartbeat?.cancel()
        heartbeat = nil
        pingStarted = nil
        latency = nil
        slowResponse = false
        supportsHandover = false
        handover = nil
        retiringSocket?.cancel()
        retiringSocket = nil
        socket?.stateUpdateHandler = nil
        socket?.cancel()
        socket = nil
        connectionPin = nil
        switching = false
        locateAfterSelection = nil
        requested = nil
        events = []
        notice = nil
        projects = []
        codexProfiles = []
        sharedWindows = []
        updateBackground([])
        panes = []
        lastTyped = nil
        typingTicket = nil
        keystrokes.removeAll()
        typingTarget = nil
        colors = []
        liveFrame = nil
        frozen = nil
        cursor = nil
        screen = nil
        waitingForTerminal = false
        missingSession = false
        requestedSession = nil
        expectedSession = nil
        code = ""
        connected = false
        remoteControl = false
        temporaryReadOnly = false
        controlPaused = false
        acceptsPhotos = false
        sentImage = false
        sendingImage = false
        status = outstanding ? pendingStage.rawValue + "，草稿已保留，请先核对终端" : awaitingReturn ? "文字已输入，回车结果未知，草稿已保留，请先核对终端" :
            (sending ? "发送结果未知，请核对终端后再操作" : reason)
        awaitingReturn = false
        showDelivery("")
        sending = false
    }
}
