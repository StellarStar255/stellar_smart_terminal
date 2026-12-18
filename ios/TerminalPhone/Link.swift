import CryptoKit
import Foundation
import Network
import SwiftUI

struct Invite: Decodable {
    let v: Int
    let host: String
    let port: UInt16
    let pin: String
    let secret: String

    var endpoint: URL? {
        var address = in_addr()
        guard v == 1, port != 0, pin.count == 64, secret.count == 43,
              !host.contains("\0"), inet_pton(AF_INET, host, &address) == 1 else { return nil }
        let ip = UInt32(bigEndian: address.s_addr)
        guard ip >> 24 == 10 || ip >> 20 == 0xac1 || ip >> 16 == 0xc0a8 ||
                ip >> 22 == 0x191 || host == "127.0.0.1" else { return nil }
        return URL(string: "wss://\(host):\(port)/")
    }
}

// Trust only the ephemeral certificate carried by this invitation. Never
// send an invitation on a redirected URL or a connection without a pin check.
private final class CertificatePin: @unchecked Sendable {
    private let lock = NSLock()
    private var result: Bool?
    var matched: Bool? { lock.withLock { result } }

    func connection(to url: URL, fingerprint: String) -> NWConnection {
        let tls = NWProtocolTLS.Options()
        sec_protocol_options_set_min_tls_protocol_version(tls.securityProtocolOptions, .TLSv12)
        sec_protocol_options_set_verify_block(tls.securityProtocolOptions, { [self] _, trust, complete in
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
        webSocket.autoReplyPing = true
        webSocket.maximumMessageSize = 1024 * 1024
        parameters.defaultProtocolStack.applicationProtocols.insert(webSocket, at: 0)
        return NWConnection(to: .url(url), using: parameters)
    }
}

@MainActor
final class Link: ObservableObject {
    @Published var status = "在电脑上打开「终端 → 手机连接当前终端」"
    @Published var code = ""
    @Published var screen: String?
    @Published var control = false
    @Published var connected = false
    @Published var draft = ""
    @Published var sending = false
    @Published var error = ""
    private var socket: NWConnection?
    private var heartbeat: Task<Void, Never>?
    private var lastResponse = ContinuousClock.now
    private var sendingText = false

    func connect(_ payload: String) {
        guard !connected, let invite = try? JSONDecoder().decode(Invite.self, from: Data(payload.utf8)),
              let url = invite.endpoint else {
            status = "请扫描 Smart Terminal 生成的二维码"
            return
        }
        let pin = CertificatePin()
        let ws = pin.connection(to: url, fingerprint: invite.pin)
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
                        self.disconnect("无法核对电脑证书，已停止连接")
                        return
                    }
                    self.status = "正在配对…"
                    self.receive(on: ws)
                    self.send(["secret": invite.secret], on: ws)
                case .waiting where ws.currentPath?.unsatisfiedReason == .localNetworkDenied:
                    self.disconnect("请在 iPhone 设置中允许 Stellar Terminal 访问本地网络")
                case .failed, .cancelled:
                    self.disconnect(self.failure(pin, host: invite.host))
                default: break
                }
            }
        }
        ws.start(queue: .main)
        heartbeat = Task {
            while !Task.isCancelled && socket === ws {
                try? await Task.sleep(for: .seconds(5))
                guard !Task.isCancelled, socket === ws else { return }
                if lastResponse.duration(to: .now) >= .seconds(20) {
                    disconnect(failure(pin, host: invite.host))
                    return
                }
                if !code.isEmpty { send(["ping": true], on: ws) }
            }
        }
    }

    private func failure(_ pin: CertificatePin, host: String) -> String {
        if pin.matched == false { return "电脑证书与配对码不一致，已拒绝连接" }
        if !code.isEmpty { return "共享已结束或连接中断，请检查电脑端状态" }
        if pin.matched == true { return "证书指纹已核对，但加密连接或配对未完成" }
        return host.hasPrefix("100.") ? "无法连接电脑，请确认两端 Tailscale 在线且允许互访" :
            "无法连接电脑，请检查本地网络权限、Wi-Fi 设备隔离或 VPN 路由"
    }

    private func receive(on ws: NWConnection) {
        ws.receiveMessage { [weak self, weak ws] data, context, _, error in
            let opcode = (context?.protocolMetadata(definition: NWProtocolWebSocket.definition)
                          as? NWProtocolWebSocket.Metadata)?.opcode
            Task { @MainActor in
                guard let self, let ws, self.socket === ws else { return }
                if error != nil || opcode == .close {
                    self.disconnect(self.code.isEmpty ? "电脑未接受配对，请确认配对码仍有效" : "共享已结束或连接中断")
                    return
                }
                if opcode == .ping || opcode == .pong {
                    self.receive(on: ws)
                    return
                }
                guard opcode == .text, let data,
                      let reply = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                    self.disconnect("无法识别电脑返回的消息")
                    return
                }
                self.lastResponse = .now
                if let value = reply["code"] as? String {
                    self.code = value
                    self.status = "请在电脑上核对数字并允许查看"
                }
                if let text = reply["screen"] as? String {
                    self.screen = text
                    self.control = reply["control"] as? Bool == true
                }
                if let ok = reply["accepted"] as? Bool {
                    if ok && self.sendingText { self.draft = "" }
                    self.sending = false
                    self.error = ok ? "" : "输入未被接受，请检查电脑端授权"
                }
                self.receive(on: ws)
            }
        }
    }

    private func send<T: Encodable>(_ values: T, on ws: NWConnection) {
        guard let data = try? JSONEncoder().encode(values) else {
            disconnect("消息编码失败")
            return
        }
        let metadata = NWProtocolWebSocket.Metadata(opcode: .text)
        let context = NWConnection.ContentContext(identifier: "terminal", metadata: [metadata])
        ws.send(content: data, contentContext: context, isComplete: true,
                completion: .contentProcessed { [weak self, weak ws] error in
            guard error != nil else { return }
            Task { @MainActor in
                guard let self, let ws, self.socket === ws else { return }
                self.disconnect("发送中断，请检查电脑端状态")
            }
        })
    }

    func submit(enter: Bool) {
        guard let ws = socket, control, !sending, enter == draft.isEmpty else { return }
        let values = enter ? ["key": "return"] : ["text": draft]
        sending = true
        sendingText = !enter
        send(values, on: ws)
    }

    func disconnect(_ reason: String = "已断开，可重新扫码") {
        heartbeat?.cancel()
        heartbeat = nil
        socket?.stateUpdateHandler = nil
        socket?.cancel()
        socket = nil
        screen = nil
        code = ""
        connected = false
        control = false
        status = sending ? "发送结果未知，请核对终端后再操作" : reason
        sending = false
    }
}
