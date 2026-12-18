import SwiftUI
import VisionKit
import AVFoundation

@main
struct TerminalPhone: App {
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

    var body: some View {
        NavigationStack {
            VStack(spacing: 16) {
                if let screen = link.screen {
                    Label(link.control ? "允许输入" : "只读 · 在电脑上开启输入", systemImage: link.control ? "keyboard" : "eye")
                        .foregroundStyle(.secondary)
                    ScrollView([.horizontal, .vertical]) {
                        Text(screen).font(.system(size: 14, design: .monospaced))
                            .fixedSize().textSelection(.enabled).padding(12)
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                    .background(Color(white: 0.08), in: RoundedRectangle(cornerRadius: 12))
                    .foregroundStyle(.white)
                    if !link.error.isEmpty { Text(link.error).foregroundStyle(.red) }
                    if link.control {
                        HStack {
                            TextField("输入文字，不含回车", text: $link.draft)
                                .autocorrectionDisabled().textInputAutocapitalization(.never)
                                .textFieldStyle(.roundedBorder)
                            Button("发送") { link.submit(enter: false) }.disabled(link.draft.isEmpty)
                            Button("回车") { confirming = true }.disabled(!link.draft.isEmpty)
                        }.disabled(link.sending)
                        Text("全屏程序可能立即响应按键。").font(.caption).foregroundStyle(.secondary)
                    }
                } else {
                    Spacer()
                    Image(systemName: "terminal").font(.system(size: 54)).foregroundStyle(.tint)
                    Text(link.status).multilineTextAlignment(.center)
                    if !link.code.isEmpty {
                        Text(link.code).font(.largeTitle.monospacedDigit()).tracking(5)
                    } else if !link.connected {
                        Button("扫码连接") {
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
            .navigationTitle("Stellar Terminal")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if link.connected { Button("断开", role: .destructive) { link.disconnect() } }
            }
            .sheet(isPresented: $scanning) {
                Scanner { value in
                    scanning = false
                    link.connect(value)
                }.ignoresSafeArea()
            }
            .confirmationDialog("向当前终端发送回车？", isPresented: $confirming, titleVisibility: .visible) {
                Button("发送回车", role: .destructive) { link.submit(enter: true) }
            }
            .onChange(of: link.control) { _, enabled in
                if !enabled { confirming = false }
            }
            .privacySensitive()
            .overlay { if phase != .active { Color.black.ignoresSafeArea() } }
            .onChange(of: phase) { _, new in
                if new == .background && link.connected { link.disconnect() }
            }
        }
    }
}
