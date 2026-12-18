import SwiftUI
import VisionKit
import AVFoundation
import UserNotifications

final class NotificationDelegate: NSObject, UNUserNotificationCenterDelegate {
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completion: @escaping (UNNotificationPresentationOptions) -> Void) {
        completion([.list, .sound])
    }
}

@main
struct TerminalPhone: App {
    private let notifications = NotificationDelegate()
    init() { UNUserNotificationCenter.current().delegate = notifications }
    var body: some Scene { WindowGroup { Console() } }
}

struct Scanner: UIViewControllerRepresentable {
    let scanned: (String) -> Void

    final class Coordinator: NSObject, DataScannerViewControllerDelegate {
        let scanned: (String) -> Void
        var done = false
        init(_ scanned: @escaping (String) -> Void) { self.scanned = scanned }
        func dataScanner(_ scanner: DataScannerViewController, didAdd addedItems: [RecognizedItem],
                         allItems: [RecognizedItem]) {
            for case .barcode(let item) in addedItems {
                if !done, let value = item.payloadStringValue {
                    done = true
                    scanner.stopScanning()
                    scanned(value)
                }
            }
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator(scanned) }
    func makeUIViewController(context: Context) -> DataScannerViewController {
        let scanner = DataScannerViewController(recognizedDataTypes: [.barcode(symbologies: [.qr])],
                                                isHighlightingEnabled: true)
        scanner.delegate = context.coordinator
        DispatchQueue.main.async {
            do { try scanner.startScanning() }
            catch { scanned("") }
        }
        return scanner
    }
    func updateUIViewController(_ controller: DataScannerViewController, context: Context) {}
}

struct Console: View {
    @Environment(\.scenePhase) private var phase
    @StateObject private var link = Link()
    @State private var scanning = false
    @State private var confirming = false
    @State private var interrupt = false

    private var reminders: some View {
        Menu {
            Button(link.notifications ? "关闭系统本地通知" : "启用系统本地通知") {
                Task { await link.toggleNotifications() }
            }
            Section("最近提醒 · 断开期间的记录会在重连时同步") {
                if link.events.isEmpty { Text("暂无提醒") }
                ForEach(link.events.reversed()) { item in
                    Button {
                        link.notice = nil
                        link.select(item.target)
                    } label: {
                        Text(item.title)
                        Text(item.date.formatted(date: .omitted, time: .shortened) + " · " +
                             (link.panes.first(where: { $0.id == item.target })?.name ?? ""))
                    }
                }
            }
        } label: {
            Image(systemName: link.notice == nil ? "bell" : "bell.badge")
        }.disabled(link.sending || link.switching)
    }

    private var keys: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                Button("Esc") { link.key("escape") }
                Button("Tab") { link.key("tab") }
                Button("↑") { link.key("up") }.accessibilityLabel("上")
                Button("↓") { link.key("down") }.accessibilityLabel("下")
                Button("←") { link.key("left") }.accessibilityLabel("左")
                Button("→") { link.key("right") }.accessibilityLabel("右")
                Button("⌫") { link.key("backspace") }.accessibilityLabel("退格")
                Button("⇧Tab") { link.key("backtab") }
                Button("Ctrl+C", role: .destructive) { interrupt = true; confirming = true }
            }.buttonStyle(.bordered).font(.callout.monospaced())
        }.disabled(link.sending || link.switching || link.target.isEmpty)
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 10) {
                if let screen = link.screen {
                    Menu {
                        ForEach(link.panes) { pane in
                            Button { link.select(pane.id) } label: {
                                Label(pane.name, systemImage: pane.id == link.target ? "checkmark" : "terminal")
                            }
                        }
                    } label: {
                        HStack {
                            Image(systemName: link.control ? "keyboard" : "eye")
                            Text(link.selectedName).lineLimit(1).truncationMode(.middle)
                            Spacer()
                            if link.panes.count > 1 { Image(systemName: "chevron.up.chevron.down") }
                        }.font(.subheadline)
                    }.disabled(link.sending || link.switching || link.panes.count < 2)
                    if let notice = link.notice {
                        HStack {
                            Button(notice.title) { link.select(notice.target); link.notice = nil }
                                .disabled(link.sending || link.switching)
                            Spacer()
                            Button("忽略") { link.notice = nil }
                        }.font(.caption)
                    }
                    if !link.control { Text("只读 · 在电脑上开启输入").font(.caption).foregroundStyle(.secondary) }
                    ScrollView([.horizontal, .vertical]) {
                        Text(screen).font(.system(size: 14, design: .monospaced))
                            .fixedSize().textSelection(.enabled).padding(12)
                    }
                    .defaultScrollAnchor(.bottomLeading)
                    .id(link.target)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                    .background(Color(white: 0.08), in: RoundedRectangle(cornerRadius: 12))
                    .foregroundStyle(.white)
                    if !link.error.isEmpty { Text(link.error).foregroundStyle(.red) }
                    if link.control {
                        keys
                        HStack {
                            TextField("输入文字，不含回车", text: $link.draft)
                                .autocorrectionDisabled().textInputAutocapitalization(.never)
                                .textFieldStyle(.roundedBorder)
                            Button("发送") { link.submit(enter: false) }.disabled(link.draft.isEmpty)
                            Button("回车") { interrupt = false; confirming = true }.disabled(!link.draft.isEmpty)
                        }.disabled(link.sending || link.switching)
                        Text("全屏程序可能立即响应按键。").font(.caption).foregroundStyle(.secondary)
                    }
                } else {
                    Spacer()
                    Image(systemName: "terminal").font(.system(size: 54)).foregroundStyle(.tint)
                    Text(link.status).multilineTextAlignment(.center)
                    if !link.code.isEmpty {
                        Text(link.code).font(.largeTitle.monospacedDigit()).tracking(5)
                    } else if !link.connected {
                        if let saved = link.saved {
                            Button("连接已配对电脑 · \(saved.host)") { link.reconnect() }
                                .buttonStyle(.borderedProminent)
                            Button("移除本机配对", role: .destructive) { link.forget() }
                        }
                        Button("扫码连接") {
                            link.disconnect("请扫描电脑上的二维码")
                            Task {
                                guard DataScannerViewController.isSupported,
                                      await AVCaptureDevice.requestAccess(for: .video),
                                      DataScannerViewController.isAvailable else {
                                    link.status = "需要支持扫码的 iPhone，并在设置中允许相机访问"
                                    return
                                }
                                scanning = true
                            }
                        }.buttonStyle(.borderedProminent)
                    }
                    if !link.connected && !link.draft.isEmpty {
                        Text("保留了上次未发送或未确认的文字").font(.caption)
                        Text(link.draft).lineLimit(3).textSelection(.enabled)
                        Button("清除草稿", role: .destructive) { link.draft = "" }
                    }
                    Spacer()
                }
            }
            .padding()
            .onAppear { link.reconnect() }
            .navigationTitle("Stellar Terminal")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if link.screen != nil { reminders }
                if link.connected { Button("断开", role: .destructive) { link.disconnect() } }
            }
            .sheet(isPresented: $scanning) {
                Scanner { value in
                    scanning = false
                    link.connect(value)
                }.ignoresSafeArea()
            }
            .confirmationDialog(interrupt ? "中断当前任务？" : "向当前终端发送回车？", isPresented: $confirming, titleVisibility: .visible) {
                Button(interrupt ? "发送 Ctrl+C" : "发送回车", role: .destructive) {
                    if interrupt { link.key("interrupt") } else { link.submit(enter: true) }
                }
            } message: {
                Text(link.selectedName)
            }
            .onChange(of: link.target) { _, _ in confirming = false }
            .onChange(of: link.control) { _, enabled in
                if !enabled { confirming = false }
            }
            .privacySensitive()
            .overlay { if phase != .active { Color.black.ignoresSafeArea() } }
            .onChange(of: phase) { _, new in
                if new == .background { link.background() }
                if new == .active { link.foreground() }
            }
        }
    }
}
