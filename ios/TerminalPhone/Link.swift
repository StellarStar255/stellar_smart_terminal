import CryptoKit
import Foundation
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

final class PinnedSession: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    let pin: String
    init(pin: String) { self.pin = pin }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = challenge.protectionSpace.serverTrust,
              let leaf = (SecTrustCopyCertificateChain(trust) as? [SecCertificate])?.first,
              SHA256.hash(data: SecCertificateCopyData(leaf) as Data)
                .map({ String(format: "%02x", $0) }).joined() == pin else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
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
    private var session: URLSession?
    private var socket: URLSessionWebSocketTask?
    private var heartbeat: Task<Void, Never>?
    private var lastResponse = ContinuousClock.now
    private var sendingText = false

    func connect(_ payload: String) {
        guard !connected, let invite = try? JSONDecoder().decode(Invite.self, from: Data(payload.utf8)),
              let url = invite.endpoint else {
            status = "请扫描 Smart Terminal 生成的二维码"
            return
        }
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 12
        let client = URLSession(configuration: config, delegate: PinnedSession(pin: invite.pin), delegateQueue: nil)
        let ws = client.webSocketTask(with: url)
        session = client
        socket = ws
        connected = true
        error = ""
        status = "正在验证电脑身份…"
        lastResponse = ContinuousClock.now
        ws.resume()
        heartbeat = Task {
            while !Task.isCancelled && socket === ws {
                try? await Task.sleep(for: .seconds(6))
                guard !Task.isCancelled, socket === ws else { return }
                if lastResponse.duration(to: .now) > .seconds(20) {
                    disconnect("连接超时，请重新配对")
                    return
                }
                if !code.isEmpty { try? await ws.send(.string(#"{"ping":true}"#)) }
            }
        }
        Task {
            do {
                try await send(["secret": invite.secret], on: ws)
                while socket === ws {
                    let message = try await ws.receive()
                    guard socket === ws else { return }
                    guard case .string(let raw) = message,
                          let data = try JSONSerialization.jsonObject(with: Data(raw.utf8)) as? [String: Any]
                    else { throw URLError(.cannotParseResponse) }
                    lastResponse = ContinuousClock.now
                    if let value = data["code"] as? String {
                        code = value
                        status = "请在电脑上核对数字并允许查看"
                    }
                    if let text = data["screen"] as? String {
                        screen = text
                        control = data["control"] as? Bool == true
                    }
                    if let ok = data["accepted"] as? Bool {
                        if ok && sendingText { draft = "" }
                        sending = false
                        error = ok ? "" : "输入未被接受，请检查电脑端授权"
                    }
                }
            } catch {
                if socket === ws { disconnect("连接中断，请检查网络和配对码后重试") }
            }
        }
    }

    private func send(_ values: [String:String], on ws: URLSessionWebSocketTask) async throws {
        let data = try JSONEncoder().encode(values)
        try await ws.send(.string(String(decoding: data, as: UTF8.self)))
    }

    func submit(enter: Bool) {
        guard let ws = socket, control, !sending, enter == draft.isEmpty else { return }
        let values = enter ? ["key": "return"] : ["text": draft]
        sending = true
        sendingText = !enter
        Task {
            do { try await send(values, on: ws) }
            catch { if socket === ws { disconnect("发送中断，请检查电脑端状态") } }
        }
    }

    func disconnect(_ reason: String = "已断开，可重新扫码") {
        heartbeat?.cancel()
        heartbeat = nil
        socket?.cancel(with: .goingAway, reason: nil)
        socket = nil
        session?.invalidateAndCancel()
        session = nil
        screen = nil
        code = ""
        connected = false
        control = false
        status = sending ? "发送结果未知，请核对终端后再操作" : reason
        sending = false
    }
}
