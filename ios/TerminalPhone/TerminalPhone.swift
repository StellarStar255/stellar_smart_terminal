import PhotosUI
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

private enum Ink {
    static let canvas = Color(red: 0.043, green: 0.050, blue: 0.067)
    static let panel = Color(red: 0.079, green: 0.090, blue: 0.115)
    static let raised = Color(red: 0.135, green: 0.150, blue: 0.181)
    static let amber = Color(red: 1, green: 0.68, blue: 0.31)
    static let muted = Color(red: 0.65, green: 0.68, blue: 0.74)
    static let rule = Color.white.opacity(0.095)
    static let live = Color(red: 0.38, green: 0.85, blue: 0.66)
}

private struct PairingArt: View {
    let verifying: Bool

    var body: some View {
        ZStack {
            Rectangle().fill(RadialGradient(colors: [Ink.amber.opacity(0.18), .clear],
                                           center: .center, startRadius: 5, endRadius: 130))
                .frame(maxWidth: 340, minHeight: 260)
            Canvas { context, size in
                for x in stride(from: 4, to: Int(size.width), by: 16) {
                    for y in stride(from: 4, to: Int(size.height), by: 16) {
                        let dot = CGRect(x: CGFloat(x), y: CGFloat(y), width: 1.8, height: 1.8)
                        context.fill(Path(ellipseIn: dot), with: .color(Ink.amber.opacity(0.42)))
                    }
                }
            }
            .mask(RadialGradient(colors: [.white, .clear], center: .center, startRadius: 66, endRadius: 167))
            VStack(spacing: 4) {
                VStack(alignment: .leading, spacing: 14) {
                    HStack(spacing: 5) {
                        ForEach(0..<3, id: \.self) { _ in
                            Circle().fill(Color.white.opacity(0.3)).frame(width: 5, height: 5)
                        }
                    }
                    Image(systemName: "chevron.right")
                        .font(.system(size: 20, weight: .heavy))
                        .overlay(alignment: .bottomTrailing) {
                            Capsule().frame(width: 16, height: 3).offset(x: 21, y: -1)
                        }
                        .foregroundStyle(Ink.amber).padding(.leading, 3)
                    ForEach([94, 64], id: \.self) { width in
                        Capsule().fill(Color.white.opacity(0.14)).frame(width: CGFloat(width), height: 3)
                    }
                }
                .frame(width: 137, height: 87, alignment: .topLeading)
                .padding(15)
                .background(LinearGradient(colors: [Ink.raised, Ink.canvas], startPoint: .topLeading, endPoint: .bottomTrailing),
                            in: RoundedRectangle(cornerRadius: 12))
                .overlay(RoundedRectangle(cornerRadius: 12).stroke(.white.opacity(0.33), lineWidth: 1.4))
                Capsule().fill(LinearGradient(colors: [.gray, .white.opacity(0.78), .gray],
                                               startPoint: .leading, endPoint: .trailing))
                    .frame(width: 196, height: 5)
            }.offset(x: -18, y: -4)

            RoundedRectangle(cornerRadius: 14).fill(Ink.canvas)
                .frame(width: 58, height: 105)
                .overlay {
                    RoundedRectangle(cornerRadius: 11)
                        .fill(LinearGradient(colors: [Ink.amber.opacity(0.29), Ink.amber.opacity(0.055)],
                                             startPoint: .topTrailing, endPoint: .bottomLeading)).padding(4)
                    VStack {
                        Capsule().frame(width: 18, height: 4).padding(.top, 9)
                        Spacer()
                        Image(systemName: verifying ? "checkmark.shield.fill" : "qrcode.viewfinder")
                            .font(.system(size: 29, weight: .medium))
                        Spacer()
                        Capsule().frame(width: 19, height: 2).padding(.bottom, 8)
                    }.foregroundStyle(Ink.amber)
                    RoundedRectangle(cornerRadius: 14).stroke(Ink.amber, lineWidth: 1.6)
                }.shadow(color: .black.opacity(0.65), radius: 9, x: -4, y: 3)
                .offset(x: 68, y: 28)
        }
        .frame(height: 210)
        .accessibilityHidden(true)
    }
}

struct Console: View {
    @Environment(\.scenePhase) private var phase
    @Environment(\.verticalSizeClass) private var verticalSize
    @StateObject private var link = Link()
    @State private var creating = false
    @State private var scanning = false
    @StateObject private var voice = Dictation()
    @State private var picking = false
    @State private var photo: PhotosPickerItem?
    @State private var imageData: Data?
    @State private var imageTarget = ""
    @State private var preparingImage = false
    @State private var confirmingInterrupt = false
    @State private var forgetting = false
    @State private var leaving = false
    @State private var typing = false
    @State private var composing = false
    @State private var editingDraft = false
    @State private var copying = false
    @State private var snapshot = ""
    @FocusState private var draftFocused: Bool
    @AppStorage("phone.textSize") private var textSize = 14.0
    @AppStorage("phone.wrap") private var wrap = true

    private var busy: Bool { link.sending || link.switching || voice.active || preparingImage || composing }
    private var terminalTitle: String {
        let parts = link.selectedName.components(separatedBy: " · ")
        guard parts.count == 3 else { return link.selectedName }
        let suffix = " - Smart Terminal"
        let window = parts[0].hasSuffix(suffix) ? String(parts[0].dropLast(suffix.count)) : parts[0]
        let name = window == parts[1] ? window : window + " · " + parts[1]
        return parts[2] == "1" && link.panes.count == 1 ? name : name + " · " + parts[2]
    }

    private var landscape: Bool { verticalSize == .compact }

    private func scan() {
        link.disconnect("请扫描电脑上的二维码")
        Task {
            guard DataScannerViewController.isSupported,
                  await AVCaptureDevice.requestAccess(for: .video),
                  DataScannerViewController.isAvailable else {
                link.status = "请使用支持扫码的 iPhone，并在设置中允许相机访问"
                return
            }
            scanning = true
        }
    }

    private var connectionPage: some View {
        GeometryReader { proxy in
            ScrollView {
                VStack(spacing: 0) {
                    HStack(spacing: 9) {
                        Image(systemName: "terminal.fill").foregroundStyle(Ink.amber).font(.title2)
                        Text("Stellar Terminal").font(.headline)
                        Spacer()
                        if link.connected || link.autoRetry {
                            Button("取消") { link.disconnect() }.foregroundStyle(Ink.muted)
                        } else if link.saved != nil {
                            Menu {
                                Button("移除本机配对", systemImage: "trash", role: .destructive) { forgetting = true }
                            } label: { Image(systemName: "ellipsis.circle").frame(width: 44, height: 44) }
                                .accessibilityLabel("配对设置")
                        }
                    }.frame(minHeight: 48)

                    Spacer(minLength: 16)
                    if !landscape { PairingArt(verifying: !link.code.isEmpty) }
                    VStack(spacing: 14) {
                        Text(link.retryAt != nil ? "等待重新连接" :
                             link.connected ? (link.code.isEmpty ? "正在连接" : "核对配对码") :
                                (link.saved == nil ? "连接电脑终端" : "连接已配对的电脑"))
                            .font(.system(.title, design: .rounded, weight: .bold)).foregroundStyle(.white)
                        if !link.code.isEmpty {
                            HStack(spacing: 6) {
                                ForEach(Array(link.code.enumerated()), id: \.offset) { position, digit in
                                    Text(String(digit)).font(.system(.title, design: .monospaced, weight: .semibold))
                                        .foregroundStyle(Ink.amber)
                                        .frame(maxWidth: 44, minHeight: 54)
                                        .background(Ink.raised, in: RoundedRectangle(cornerRadius: 10))
                                        .padding(.leading, position == 3 ? 6 : 0)
                                }
                            }.accessibilityElement(children: .ignore).accessibilityLabel(link.code)
                        } else if link.connected {
                            ProgressView().tint(Ink.amber)
                        } else if let saved = link.saved {
                            Label(saved.host, systemImage: "desktopcomputer")
                                .font(.system(.body, design: .monospaced)).foregroundStyle(Ink.amber)
                        }
                        if link.status == Link.initialStatus {
                            Text("在电脑的「终端」菜单中选择\n「手机连接当前终端」，生成二维码。")
                        } else {
                            Text(link.status)
                        }
                        if let retryAt = link.retryAt {
                            TimelineView(.periodic(from: .now, by: 1)) { tick in
                                let left = max(0, Int(ceil(retryAt.timeIntervalSince(tick.date))))
                                Text("\(left) 秒后自动重试").monospacedDigit()
                                    .font(.subheadline).foregroundStyle(Ink.amber)
                            }
                        }
                    }
                    .multilineTextAlignment(.center).lineSpacing(5)
                    .foregroundStyle(Ink.muted)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.top, 12)
                    if !link.connected && !link.draft.isEmpty {
                        VStack(spacing: 6) {
                            Text("保留的草稿").foregroundStyle(Ink.muted)
                            Text(link.draft).lineLimit(3).textSelection(.enabled)
                            Button("清除草稿", role: .destructive) { link.draft = "" }
                        }.font(.callout).padding(.top, 14)
                    }
                    Spacer(minLength: 36)
                    if !link.connected {
                        Button {
                            if link.saved == nil { scan() } else { link.reconnect() }
                        } label: {
                            Label(link.saved == nil ? "扫码连接" : (link.retryAt == nil ? "重新连接" : "立即重试"),
                                  systemImage: link.saved == nil ? "qrcode.viewfinder" : "arrow.clockwise")
                                .font(.headline).frame(maxWidth: .infinity, minHeight: 54)
                                .background(Ink.amber, in: RoundedRectangle(cornerRadius: 16))
                                .foregroundStyle(Ink.canvas)
                        }.buttonStyle(.plain)
                        if link.saved != nil {
                            Button("扫描新二维码", systemImage: "qrcode.viewfinder", action: scan)
                                .frame(minHeight: 44).padding(.top, 6)
                        }
                    }
                    Label("加密直连 · 局域网或 Tailscale", systemImage: "lock.fill")
                        .font(.footnote).foregroundStyle(Ink.muted).padding(.vertical, 20)
                }
                .padding(.horizontal, 24)
                .frame(maxWidth: 510)
                .frame(minHeight: proxy.size.height)
            }
            .scrollBounceBehavior(.basedOnSize)
        }
    }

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
                .font(.system(size: 18)).frame(width: 42, height: 44)
        }.allowsHitTesting(!busy).accessibilityLabel(link.notice == nil ? "提醒" : "有新提醒")
    }

    private var header: some View {
        HStack(spacing: 0) {
            Menu {
                ForEach(link.panes) { pane in
                    Button {
                        typing = false
                        link.select(pane.id)
                    } label: {
                        Label {
                            Text(pane.name)
                            if let activity = pane.activity { Text(activity) }
                        } icon: {
                            Image(systemName: pane.id == link.target ? "checkmark" : "terminal")
                        }
                    }
                }
            } label: {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 6) {
                        Text(terminalTitle).font(.headline).lineLimit(1).truncationMode(.middle)
                        if link.panes.count > 1 {
                            Image(systemName: "chevron.up.chevron.down").font(.caption2.bold())
                        }
                    }
                    if !landscape {
                        HStack(spacing: 6) {
                            Circle().fill(Ink.live).frame(width: 7, height: 7)
                            Text(link.switching ? "正在切换" : (link.control ? "可输入" : "只读"))
                            if let activity = link.panes.first(where: { $0.id == link.target })?.activity { Text("·  " + activity) }
                        }.font(.caption).foregroundStyle(Ink.muted)
                    }
                }
                .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                .contentShape(Rectangle())
            }.disabled(link.panes.count < 2).allowsHitTesting(!busy)
            reminders
            Menu {
                Button("新建终端或启动 Codex", systemImage: "plus.rectangle.on.rectangle") {
                    typing = false
                    creating = true
                }.disabled(busy)
                Button("选取终端文字", systemImage: "text.viewfinder") {
                    typing = false
                    snapshot = link.screen ?? ""
                    copying = true
                }
                Section("终端显示") {
                    Toggle("适应屏幕宽度", isOn: $wrap)
                    ControlGroup {
                        Button("缩小字号", systemImage: "textformat.size.smaller") {
                            textSize -= 1
                        }.disabled(textSize <= 10)
                        Button("重置字号", systemImage: "arrow.counterclockwise") { textSize = 14 }
                        Button("放大字号", systemImage: "textformat.size.larger") {
                            textSize += 1
                        }.disabled(textSize >= 24)
                    }
                }
                Button("断开连接", systemImage: "power", role: .destructive) { leaving = true }
            } label: {
                Image(systemName: "ellipsis.circle").font(.system(size: 20)).frame(width: 42, height: 44)
            }.accessibilityLabel("终端设置与断开连接")
        }
        .foregroundStyle(.white)
        .padding(.leading, 16).padding(.trailing, 5).padding(.vertical, landscape ? 0 : 6)
        .background(Ink.panel)
        .overlay(alignment: .bottom) { Divider() }
    }

    private func shortcut(_ name: String) {
        link.typeKey(name, to: link.target)
    }

    private var keys: some View {
        HStack(spacing: 4) {
            Menu {
                Button("编辑多行文字", systemImage: "square.and.pencil") {
                    typing = false
                    editingDraft = true
                    draftFocused = true
                }
                Button("语音听写", systemImage: "mic") {
                    editingDraft = true
                    dictate()
                }
                Button("照片或截图", systemImage: "photo") {
                    typing = false
                    picking = true
                }.disabled(!link.acceptsPhotos)
                Divider()
                Button("Shift + Tab") { shortcut("backtab") }
                Button("Ctrl+C · 中断任务", role: .destructive) { confirmingInterrupt = true }
            } label: {
                Image(systemName: "plus.circle").font(.title3).frame(width: 32, height: 42)
            }.buttonStyle(.plain).accessibilityLabel("更多输入方式").allowsHitTesting(!busy)
            Button("Esc") { shortcut("escape") }
            Button("Tab") { shortcut("tab") }
            ForEach(["left", "up", "down", "right"], id: \.self) { key in
                Button { shortcut(key) } label: { Image(systemName: "arrow." + key) }
                    .accessibilityLabel(["left":"向左", "up":"向上", "down":"向下", "right":"向右"][key] ?? key)
            }
            Button { shortcut("backspace") } label: { Image(systemName: "delete.left") }
                .accessibilityLabel("退格")
            Button { shortcut("return") } label: { Image(systemName: "return") }
                .accessibilityLabel("回车")
            Button { typing.toggle() } label: {
                Image(systemName: typing ? "keyboard.chevron.compact.down" : "keyboard")
                    .foregroundStyle(Ink.amber)
            }.accessibilityLabel(typing ? "收起键盘" : "打开键盘")
        }
        .buttonStyle(Keycap())
        .disabled((link.sending && !link.streaming) || link.switching || link.target.isEmpty)
        .allowsHitTesting(!composing)
        .font(.system(.subheadline, design: .monospaced, weight: .medium))
        .foregroundStyle(Color.white.opacity(0.92))
        .frame(minHeight: 42)
    }

    private struct Keycap: ButtonStyle {
        func makeBody(configuration: Configuration) -> some View {
            configuration.label
                .lineLimit(1).minimumScaleFactor(0.7)
                .frame(maxWidth: .infinity, minHeight: 34)
                .background(configuration.isPressed ? Ink.amber.opacity(0.45) : Ink.raised,
                            in: RoundedRectangle(cornerRadius: 8))
                .frame(minHeight: 42).contentShape(Rectangle())
        }
    }

    private func endEditing() {
        typing = false
        composing = false
        editingDraft = false
        draftFocused = false
    }

    private func clearInputTools() {
        voice.stop()
        photo = nil
        preparingImage = false
        imageData = nil
        imageTarget = ""
    }

    private func dictate() {
        typing = false
        let prefix = link.draft
        let id = link.target
        link.error = ""
        voice.start(update: { words in
            if link.target == id && link.control { link.draft = prefix + words }
        }, failure: { link.error = $0 })
    }

    private var attachment: some View {
        HStack {
            if let imageData, let preview = UIImage(data: imageData) {
                Image(uiImage: preview).resizable().scaledToFit().frame(width: 68, height: 52)
                Text("图片将发送到 " + link.selectedName).font(.caption).lineLimit(2)
                Spacer()
                Button("移除") { clearInputTools() }
                Button("发送图片") { link.sendImage(imageData, to: imageTarget) }
                    .buttonStyle(.bordered).disabled(!link.acceptsPhotos)
            } else if preparingImage {
                ProgressView()
                Text("正在准备图片…").font(.caption)
                Spacer()
                Button("取消") { clearInputTools() }
            }
        }.disabled(link.sending)
    }

    private var composer: some View {
        VStack(spacing: 8) {
            TextField("编辑文字", text: $link.draft, axis: .vertical)
                .lineLimit(1...5).disabled(voice.active || link.sending)
                .focused($draftFocused).autocorrectionDisabled().textInputAutocapitalization(.never)
                .font(.system(.body, design: .monospaced)).padding(10)
                .background(Ink.canvas, in: RoundedRectangle(cornerRadius: 10))
            HStack {
                Button("收起") { voice.stop(); editingDraft = false }
                Spacer()
                if voice.active {
                    Button("停止听写") { voice.stop() }.foregroundStyle(.red)
                } else {
                    Button("只输入") { link.submit(execute: false) }.disabled(link.draft.isEmpty)
                    Button("发送") { link.submit() }.disabled(link.draft.isEmpty).buttonStyle(.borderedProminent)
                }
            }.disabled(link.sending)
        }
        .onChange(of: link.sending) { wasSending, sending in
            if wasSending && !sending && link.draft.isEmpty { editingDraft = false }
        }
    }

    private func terminal(_ screen: String) -> some View {
        VStack(spacing: 0) {
            header
            let destination = link.target
            TerminalReader(screen: screen, cursor: link.cursor,
                           enabled: link.control && !link.switching && !editingDraft && !preparingImage && imageData == nil,
                           typing: $typing, composing: $composing,
                           sendText: { link.type($0, to: destination) },
                           sendKey: { link.typeKey($0, to: destination) }, size: $textSize, wrap: wrap)
                .id(link.target)
            if !link.error.isEmpty {
                Text(link.error).font(.footnote).foregroundStyle(.red).padding(8)
            } else if link.sentImage {
                Label("图片已粘贴，请核对终端后再回车", systemImage: "checkmark.circle")
                    .font(.footnote).foregroundStyle(Ink.live).padding(8)
            }
            VStack(spacing: 4) {
                if link.control {
                    if preparingImage || imageData != nil { attachment }
                    if editingDraft { composer }
                    else if imageData == nil && !preparingImage { keys }
                } else {
                    Label("当前只读，可在电脑上允许输入", systemImage: "lock")
                        .font(.footnote).foregroundStyle(Ink.muted).padding(.vertical, 10)
                }
            }
            .padding(.horizontal, 12).padding(.top, 5).padding(.bottom, 7)
            .frame(maxWidth: .infinity).background(Ink.panel.ignoresSafeArea(edges: .bottom))
            .overlay(alignment: .top) { Divider() }
        }
    }

    var body: some View {
        ZStack {
            Ink.canvas.ignoresSafeArea()
            if let screen = link.screen { terminal(screen) } else { connectionPage }
        }
        .preferredColorScheme(.dark)
        .tint(Ink.amber)
        .onAppear { link.startOnce() }
        .confirmationDialog("断开后电脑上的任务仍会继续运行", isPresented: $leaving, titleVisibility: .visible) {
            Button("断开连接", role: .destructive) { link.disconnect() }
        }
        .confirmationDialog("仅移除手机上的配对记录？", isPresented: $forgetting, titleVisibility: .visible) {
            Button("移除本机配对", role: .destructive) { link.forget() }
        } message: { Text("如需撤销授权，请在电脑上移除设备。") }
        .sheet(isPresented: $copying, onDismiss: { snapshot = "" }) {
            NavigationStack {
                TextEditor(text: .constant(snapshot))
                    .font(.system(size: textSize, design: .monospaced))
                    .padding(.horizontal).navigationTitle("选取终端文字")
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbar { Button("完成") { copying = false } }
            }
        }
        .sheet(isPresented: $creating) {
            NavigationStack {
                List {
                    if link.projects.isEmpty {
                        Text("请在电脑的手机连接窗口允许输入，勾选「允许从手机新建终端或启动 Codex」，再确认项目目录。")
                    }
                    ForEach(link.projects) { project in
                        Section {
                            Button("新建终端", systemImage: "terminal") {
                                creating = false
                                link.create("shell", project: project.id)
                            }
                            Button("启动 Codex", systemImage: "play.circle") {
                                creating = false
                                link.create("codex", project: project.id)
                            }
                        } header: { Text(project.name).textCase(nil) }
                    }
                }
                .navigationTitle("选择项目").navigationBarTitleDisplayMode(.inline)
                .toolbar { Button("取消") { creating = false } }
            }.tint(Ink.amber).presentationDetents([.medium, .large])
        }
        .sheet(isPresented: $scanning) {
            Scanner { value in
                scanning = false
                link.connect(value)
            }.ignoresSafeArea()
        }
        .confirmationDialog("中断当前任务？", isPresented: $confirmingInterrupt, titleVisibility: .visible) {
            Button("发送 Ctrl+C", role: .destructive) { link.key("interrupt") }
        } message: {
            Text(link.selectedName)
        }
        .photosPicker(isPresented: $picking, selection: $photo, matching: .images)
        .task(id: photo) {
            guard let photo else { return }
            preparingImage = true
            imageTarget = link.target
            link.sentImage = false
            link.error = ""
            defer { if !Task.isCancelled { preparingImage = false } }
            do {
                guard let data = try await photo.loadTransferable(type: Data.self) else {
                    throw CocoaError(.fileReadCorruptFile)
                }
                let encoded = try await Task.detached(priority: .userInitiated) {
                    try PhotoEncoder.encode(data)
                }.value
                guard !Task.isCancelled, link.target == imageTarget, link.control else { return }
                imageData = encoded
            } catch {
                if !Task.isCancelled { link.error = "无法读取或压缩图片，请选择较小的照片"; clearInputTools() }
            }
        }
        .onChange(of: link.sentImage) { _, sent in if sent { clearInputTools() } }
        .onChange(of: link.target) { _, _ in confirmingInterrupt = false; link.sentImage = false; endEditing(); clearInputTools() }
        .onChange(of: link.control) { _, enabled in
            if !enabled { confirmingInterrupt = false; endEditing(); clearInputTools() }
        }
        .onChange(of: link.screen == nil) { _, disconnected in
            if disconnected { copying = false; snapshot = ""; creating = false; leaving = false; typing = false }
        }
        .privacySensitive()
        .overlay { if phase != .active { Color.black.ignoresSafeArea() } }
        .onChange(of: phase) { _, new in
            if new == .background {
                voice.stop()
                link.background()
            }
            if new == .active { link.foreground() }
        }
    }
}
