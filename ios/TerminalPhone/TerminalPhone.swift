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

enum BackgroundPreview: String, CaseIterable {
    case normal, blurred, hidden
    static let key = "phone.backgroundPreview"

    var title: String {
        switch self {
        case .normal: "正常显示"
        case .blurred: "模糊显示"
        case .hidden: "完全隐藏"
        }
    }
}

// Cover the scene's windows during deactivation, including presented sheets.
// Never capture terminal text in an image or hold a reference to the window.
@MainActor
private final class PreviewShield: UIVisualEffectView {
    static func update(_ scene: UIWindowScene, mode: BackgroundPreview) {
        for window in scene.windows where window.windowLevel == .normal {
            let previous = window.subviews.compactMap { $0 as? PreviewShield }.first
            guard mode != .normal, !window.isHidden else {
                previous?.removeFromSuperview()
                continue
            }
            let shield = previous ?? PreviewShield(effect: nil)
            shield.isUserInteractionEnabled = false
            shield.accessibilityElementsHidden = true
            shield.autoresizingMask = [.flexibleWidth, .flexibleHeight]
            shield.frame = window.bounds
            shield.effect = mode == .blurred ? UIBlurEffect(style: .systemThickMaterialDark) : nil
            shield.backgroundColor = mode == .hidden ? .black : .clear
            window.addSubview(shield)
        }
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

// Evaluate large SwiftUI subtrees in separate body calls. Building the entire
// console, header menus and composer inline exhausts the device stack in Debug.
private struct ConsoleLayer<Content: View>: View {
    @ViewBuilder let content: () -> Content
    var body: some View { content() }
}

// Compare only inputs that change the visible commands. Live terminal frames
// must not replace a native menu while a user is scrolling it.
struct StableMenu<Key: Equatable, Content: View>: View, Equatable {
    let state: Key
    @ViewBuilder let content: () -> Content
    static func == (lhs: Self, rhs: Self) -> Bool { lhs.state == rhs.state }
    var body: some View { content() }
}

private struct ComputerOption: Equatable {
    let pin: String
    let label: String
}

private struct PaneMenuState: Equatable {
    let origin: Link.MenuContext
    let session, id, project: String
    let folder: String?
    let shortcut: Link.ProjectLink?
    let saved, pinned, current, busy, locate, copyPath: Bool
    let launchWindow: SharedWindow?
}

private struct InputMenuState: Equatable {
    let program: Link.InputProgram
    let origin: Link.MenuContext
    let busy, landscape, replies, commands, photos, pasted, conversation: Bool
}

// Resolve reminders once per presentation. New arrivals update the badge
// immediately but cannot insert a row under the user's finger.
private struct ReminderButton: UIViewRepresentable, Equatable {
    static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.link === rhs.link && lhs.badge == rhs.badge
    }

    let link: Link
    let badge: ReminderBadge
    let showAll: () -> Void

    func makeUIView(context: Context) -> UIButton {
        let button = UIButton(type: .system)
        button.tintColor = .white
        button.showsMenuAsPrimaryAction = true
        button.menu = UIMenu(children: [UIDeferredMenuElement.uncached { [weak link, showAll] complete in
            guard let link else { complete([]); return }
            let origin = link.menuContext
            let all = UIAction(title: "所有电脑的待处理事项", image: UIImage(systemName: "list.bullet")) { _ in showAll() }
            let notifications = UIAction(title: link.notifications ? "关闭系统本地通知" : "启用系统本地通知") { _ in
                Task { await link.toggleNotifications() }
            }
            // Resolve at menu opening, then keep rows still under the finger.
            // A live command may finish or a session may be replaced before tap.
            let pending = link.attentionPanes.filter { $0.id != link.target || link.missingSession }
            var sections = [UIMenuElement]()
            if !pending.isEmpty {
                let titles = link.paneTitles
                let quick = pending.prefix(5).compactMap { pane -> UIAction? in
                    guard let status = link.signal(for: pane, pendingOnly: true) else { return nil }
                    let dot = UIImage(systemName: "circle.fill")?.withTintColor(status.color, renderingMode: .alwaysOriginal)
                    let action = UIAction(title: titles.listTitle(pane), image: dot) { [weak link] _ in
                        link?.chooseReminder(pane, signal: status, from: origin)
                    }
                    action.subtitle = [status.title, pane.project, pane.inputStatus ?? ""]
                        .filter { !$0.isEmpty }.joined(separator: " · ")
                    return action
                }
                sections.append(UIMenu(title: "快速切换 · 其他终端", options: .displayInline, children: quick))
            }
            var items = link.events.reversed().map { event in
                let pane = link.panes.first { $0.id == event.target }
                let action = UIAction(title: event.title) { [weak link] _ in
                    guard let link, let pane, link.acceptsPane(pane, from: origin),
                          !link.sending else { return }
                    if link.notice?.id == event.id { link.notice = nil }
                    link.choose(pane)
                }
                action.subtitle = event.date.formatted(date: .omitted, time: .shortened) + " · " + (pane?.name ?? "终端已关闭")
                if pane == nil { action.attributes = .disabled }
                return action
            }
            if items.isEmpty { items = [UIAction(title: "暂无提醒", attributes: .disabled) { _ in }] }
            sections += [all, notifications, UIMenu(title: "最近提醒 · 断开期间的记录会在重连时同步",
                                                    options: .displayInline, children: items)]
            complete(sections)
        }])
        return button
    }

    func updateUIView(_ button: UIButton, context: Context) {
        button.accessibilityLabel = badge.signal == nil ? "提醒" : "有新提醒"
        button.accessibilityValue = badge.description
        if button.currentImage == nil {
            button.setImage(UIImage(systemName: "bell", withConfiguration: UIImage.SymbolConfiguration(pointSize: 18)), for: .normal)
        }
    }
}

private struct StatusDot: View {
    let signal: PaneSignal?
    var body: some View {
        if let signal {
            Circle().fill(Color(uiColor: signal.color)).frame(width: 9, height: 9)
                .accessibilityLabel(signal.title)
        }
    }
}

// The gesture overlay receives touches instead of the SwiftUI button below it.
private final class PaneSwitchTouchView: UIView {
    override func touchesBegan(_ touches: Set<UITouch>, with event: UIEvent?) {
        backgroundColor = UIColor.white.withAlphaComponent(0.16)
    }

    override func touchesMoved(_ touches: Set<UITouch>, with event: UIEvent?) {
        guard let touch = touches.first else { return }
        backgroundColor = bounds.contains(touch.location(in: self)) ? UIColor.white.withAlphaComponent(0.16) : .clear
    }

    override func touchesEnded(_ touches: Set<UITouch>, with event: UIEvent?) {
        backgroundColor = .clear
    }

    override func touchesCancelled(_ touches: Set<UITouch>, with event: UIEvent?) {
        backgroundColor = .clear
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        layer.cornerRadius = min(bounds.width, bounds.height) / 2
    }
}

// Keep the SwiftUI button for VoiceOver. UIKit distinguishes a release after
// a hold from a tap and lets a scrolling list cancel the gesture.
private struct PeekTouch: UIViewRepresentable {
    let link: Link
    let pane: Pane
    let tap: () -> Void
    let isPaneSwitch: Bool

    @MainActor final class Coordinator: NSObject {
        var source: PeekTouch
        var ticket: String?
        init(_ source: PeekTouch) { self.source = source }
        @objc func tapped() { source.tap() }
        @objc func held(_ gesture: UILongPressGestureRecognizer) {
            switch gesture.state {
            case .began:
                source.link.beginPeek(source.pane)
                ticket = source.link.peek?.ticket
            case .ended, .cancelled, .failed:
                close()
            default: break
            }
        }
        func close() {
            if let ticket, source.link.peek?.ticket == ticket { source.link.endPeek() }
            ticket = nil
        }
    }
    func makeCoordinator() -> Coordinator { Coordinator(self) }
    func makeUIView(context: Context) -> UIView {
        let view = isPaneSwitch ? PaneSwitchTouchView() : UIView()
        let hold = UILongPressGestureRecognizer(target: context.coordinator, action: #selector(Coordinator.held))
        hold.minimumPressDuration = 0.38
        let tap = UITapGestureRecognizer(target: context.coordinator, action: #selector(Coordinator.tapped))
        tap.require(toFail: hold)
        view.addGestureRecognizer(hold)
        view.addGestureRecognizer(tap)
        return view
    }
    func updateUIView(_ view: UIView, context: Context) { context.coordinator.source = self }
    static func dismantleUIView(_ view: UIView, coordinator: Coordinator) { coordinator.close() }
}

private struct PeekCard: View {
    @ObservedObject var link: Link
    var body: some View {
        if let card = link.peek {
            GeometryReader { bounds in
                let lines = min(12, max(2, Int((bounds.size.height * 0.62 - 76) / 18)))
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        StatusDot(signal: link.signal(for: card.pane))
                        Text(link.paneLabel(card.pane)).font(.headline).lineLimit(1).truncationMode(.middle)
                        Spacer()
                        Text("松开返回").font(.caption).foregroundStyle(.secondary)
                    }
                    Text(card.caption).font(.caption).foregroundStyle(.secondary)
                    if !card.text.isEmpty {
                        Divider()
                        Text(verbatim: card.text.split(separator: "\n", omittingEmptySubsequences: false)
                            .suffix(lines).joined(separator: "\n"))
                            .font(.system(size: 13, design: .monospaced))
                            .lineLimit(lines).truncationMode(.head)
                    }
                }
                .foregroundStyle(.white).padding(14).frame(maxWidth: 560, alignment: .leading)
                .background(Ink.panel, in: RoundedRectangle(cornerRadius: 16))
                .overlay(RoundedRectangle(cornerRadius: 16).stroke(.white.opacity(0.18)))
                .shadow(color: .black.opacity(0.4), radius: 12)
                .padding(12).frame(maxWidth: .infinity)
            }.allowsHitTesting(false)
        }
    }
}

// Resolve the rows once per opening. Keep the provider current without
// replacing the presented menu as permissions and drafts change.
private struct SettingsButton: UIViewRepresentable {
    let items: () -> [UIMenuElement]
    final class Coordinator {
        var items: (() -> [UIMenuElement])?
    }
    func makeCoordinator() -> Coordinator { Coordinator() }
    func makeUIView(context: Context) -> UIButton {
        let button = UIButton(type: .system)
        button.tintColor = .white
        button.setImage(UIImage(systemName: "ellipsis.circle",
                                withConfiguration: UIImage.SymbolConfiguration(pointSize: 20)), for: .normal)
        button.accessibilityLabel = "终端设置与断开连接"
        button.showsMenuAsPrimaryAction = true
        button.menu = UIMenu(children: [UIDeferredMenuElement.uncached { [weak source = context.coordinator] complete in
            complete(source?.items?() ?? [])
        }])
        return button
    }
    func updateUIView(_ button: UIButton, context: Context) {
        context.coordinator.items = items
    }
}

enum Ink {
    static let canvas = Color(red: 0.043, green: 0.050, blue: 0.067)
    static let panel = Color(red: 0.079, green: 0.090, blue: 0.115)
    static let raised = Color(red: 0.135, green: 0.150, blue: 0.181)
    static let amber = Color(red: 1, green: 0.68, blue: 0.31)
    static let muted = Color(red: 0.65, green: 0.68, blue: 0.74)
    static let rule = Color.white.opacity(0.095)
    static let live = Color(red: 0.38, green: 0.85, blue: 0.66)
}

enum ShortcutKey: String, CaseIterable, Identifiable {
    case escape, tab, left, up, down, right, backspace, enter = "return", backtab, interrupt
    var id: String { rawValue }
    static let defaults = "escape,tab,left,up,down,right,backspace,return"

    static func decode(_ value: String) -> [ShortcutKey] {
        var seen = Set<ShortcutKey>()
        return value.split(separator: ",").compactMap { ShortcutKey(rawValue: String($0)) }
            .filter { seen.insert($0).inserted }
    }

    var title: String {
        switch self {
        case .escape: "Esc"
        case .tab: "Tab"
        case .backtab: "Shift+Tab"
        case .interrupt: "Ctrl+C"
        case .left: "向左"
        case .right: "向右"
        case .up: "向上"
        case .down: "向下"
        case .enter: "回车"
        case .backspace: "退格"
        }
    }

    var gestureHint: String {
        switch self {
        case .left, .right: "左右滑动移动光标，长按连续移动"
        case .up, .down: "左右滑动移动光标"
        case .backspace: "长按连续删除"
        default: ""
        }
    }

    var symbol: String? {
        switch self {
        case .left, .right, .up, .down: "arrow." + rawValue
        case .backspace: "delete.left"
        case .enter: "return"
        default: nil
        }
    }
}

private struct ShortcutEditor: View {
    @Binding var layout: String
    @AppStorage("phone.draftCorrection") private var draftCorrection = false
    @Environment(\.dismiss) private var dismiss
    private var keys: [ShortcutKey] { ShortcutKey.decode(layout) }
    private func save(_ items: [ShortcutKey]) { layout = items.map(\.rawValue).joined(separator: ",") }

    var body: some View {
        NavigationStack {
            List {
                Section("按键栏预览") {
                    if keys.isEmpty {
                        Text("已隐藏全部快捷键，可在下方添加").foregroundStyle(.secondary)
                    } else {
                        ScrollView(.horizontal, showsIndicators: false) {
                            HStack {
                                ForEach(keys) { key in
                                    Text(key.title).font(.caption.monospaced()).padding(7)
                                        .background(.quaternary, in: RoundedRectangle(cornerRadius: 6))
                                }
                            }
                        }
                    }
                }
                Section {
                    Toggle("草稿自动纠错", isOn: $draftCorrection)
                } footer: {
                    Text("仅在编辑草稿时使用系统纠错。输入命令或路径时建议关闭。")
                }
                Section("按住右侧手柄调整顺序") {
                    ForEach(keys) { key in
                        Text(key.title)
                    }
                    .onMove { source, destination in
                        var items = keys
                        items.move(fromOffsets: source, toOffset: destination)
                        save(items)
                    }
                    .onDelete { offsets in
                        var items = keys
                        items.remove(atOffsets: offsets)
                        save(items)
                    }
                }
                Section("添加按键") {
                    ForEach(ShortcutKey.allCases.filter { !keys.contains($0) }) { key in
                        Button { save(keys + [key]) } label: { Label(key.title, systemImage: "plus.circle") }
                    }
                }
                Button("恢复默认布局") { layout = ShortcutKey.defaults }
            }
            .environment(\.editMode, .constant(.active))
            .navigationTitle("自定义按键栏").navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("完成") { dismiss() } }
        }
    }
}

private struct CodexDestination: Identifiable {
    let id = UUID()
    let project: Project
    let window: SharedWindow?
    let origin: Link.MenuContext
}

private struct CodexPicker: View {
    @ObservedObject var link: Link
    let destination: CodexDestination
    let start: (CodexProfile?) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var selected: CodexProfile?
    @State private var confirming = false

    init(link: Link, destination: CodexDestination, start: @escaping (CodexProfile?) -> Void) {
        self.link = link
        self.destination = destination
        self.start = start
        _selected = State(initialValue: link.lastCodexProfile)
    }

    private func option(_ profile: CodexProfile?) -> some View {
        Button { selected = profile } label: {
            HStack {
                Text(profile?.title ?? "默认启动（不套用预设）").foregroundStyle(.primary)
                Spacer()
                if selected == profile { Image(systemName: "checkmark") }
            }
        }
        .accessibilityAddTraits(selected == profile ? .isSelected : [])
    }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    option(nil)
                    ForEach(link.codexProfiles) { profile in option(profile) }
                } header: {
                    Text(destination.project.name).textCase(nil)
                } footer: {
                    Text("下次会选中这台电脑上最近成功启动的配置。")
                }
                Button("启动 Codex") {
                    if selected?.full == true { confirming = true }
                    else { start(selected) }
                }
                .disabled(selected.map { !link.codexProfiles.contains($0) } ?? false)
                if let selected, !link.codexProfiles.contains(selected) {
                    Text("预设或授权已变化，请重新选择。").foregroundStyle(.secondary)
                }
                if !link.menuWarning.isEmpty { Text(link.menuWarning).foregroundStyle(.orange) }
            }
            .navigationTitle("Codex 启动方式").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } } }
            .alert("允许 Codex 完全访问？", isPresented: $confirming) {
                Button("取消", role: .cancel) {}
                Button("确认启动", role: .destructive) {
                    if let selected, selected.full { start(selected) }
                }
            } message: {
                Text("Codex 可访问电脑上的文件和网络，操作范围不限于当前项目。")
            }
        }
        .presentationDetents([.medium, .large])
    }
}

struct Console: View {
    private static let previousPaneSymbol = "rectangle.on.rectangle.angled.fill"

    @Environment(\.scenePhase) private var phase
    @Environment(\.verticalSizeClass) private var verticalSize
    @StateObject private var link = Link()
    @State private var creating = false
    @State private var endingBackground: (project: Project, origin: Link.MenuContext)?
    @State private var backgroundChoice: (project: Project, origin: Link.MenuContext)?
    @State private var projectCodex: CodexDestination?
    @State private var windowCodex: CodexDestination?
    @State private var launchChoice: (project: Project, origin: Link.MenuContext)?
    @State private var scanning = false
    @State private var renamingComputer: Invite?
    @State private var computerAlias = ""
    @State private var computerGroup = ""
    @State private var groupFilter = ""
    @State private var choosingComputer = false
    @AppStorage("phone.landscapeReplies") private var landscapeReplies = false
    @AppStorage("phone.showReplies") private var showReplies = true
    @AppStorage("phone.swipeRecents") private var swipeRecents = false
    @State private var showingAttention = false
    @State private var attentionPin: String?

    private func openAttention(_ pin: String) {
        attentionPin = pin
        if choosingComputer { choosingComputer = false; return }
        if link.activePin == pin && link.screen != nil {
            attentionPin = nil
            showingAttention = true
        } else {
            link.switchComputer(pin)
            if link.saved?.pin != pin { attentionPin = nil }
        }
    }

    private func watchComputers() async {
        guard phase == .active else { return }
        let monitor = link.monitorPeers()
        defer { monitor.cancel() }
        var initial = true
        while !Task.isCancelled {
            if !link.searching && (choosingComputer || (!link.connected && !scanning && !enteringAddress && !showingIncidents)) {
                if initial { link.refreshComputers() } else { link.pollComputers() }
                initial = false
            }
            do { try await Task.sleep(for: .seconds(30), tolerance: .milliseconds(200)) }
            catch { return }
        }
    }
    @State private var showingIncidents = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var paneSwitchTaps = 0
    @State private var choosingPane = false
    private enum SidebarLayout {
        case compact, portrait, wide
        init(_ size: CGSize) {
            if size.width < 760 { self = .compact }
            else if size.width >= 940 && size.width > size.height { self = .wide }
            else { self = .portrait }
        }
    }
    @State private var sidebarLayout = SidebarLayout.compact
    @AppStorage("pad.showSidebar") private var wideSidebar = true
    @State private var portraitSidebar = false
    @State private var searchingSidebar = false
    private var isPad: Bool { UIDevice.current.userInterfaceIdiom == .pad }
    private var docked: Bool {
        sidebarLayout == .wide ? wideSidebar : sidebarLayout == .portrait && portraitSidebar
    }

    private func showPanes() {
        switch sidebarLayout {
        case .compact: choosingPane = true
        case .portrait: portraitSidebar = true
        case .wide: wideSidebar = true
        }
    }

    private func hideSidebar() {
        if sidebarLayout == .wide { wideSidebar = false } else { portraitSidebar = false }
        searchingSidebar = false
        paneQuery = ""
        filter = .all
        link.clearProjectFilter()
    }
    @State private var paneHeight: PresentationDetent = .large
    @State private var paneOptions: (pane: Pane, state: PaneMenuState, title: String)?
    @State private var renamePane: (pane: Pane, origin: Link.MenuContext)?
    @State private var paneAlias = ""
    @State private var paneQuery = ""
    @State private var windowChoice: (window: SharedWindow, origin: Link.MenuContext)?
    @AppStorage("phone.hand") private var hand = "none"
    @State private var fullEditor: DraftKey?
    @State private var filter: Link.PaneFilter = .all
    @AppStorage("phone.pinnedBar") private var pinnedBar = false
    @State private var editingKeys = false
    @AppStorage("phone.draftCorrection") private var draftCorrection = false
    @AppStorage("phone.shortcutLayout") private var shortcutLayout = ShortcutKey.defaults
    @State private var lastOverview: String?
    @State private var manualAddress = ""
    @State private var enteringAddress = false
    @StateObject private var voice = Dictation()
    @State private var photoStudio: PhotoStudio.Request?
    @State private var previews: [Data] = []
    @State private var gallery: PhotoGallery?
    private var imageData: Data? { previews.first }
    @State private var imageTarget = ""
    @State private var imageKey: DraftKey?
    @State private var interruptOrigin: Link.MenuContext?
    @State private var changingInput: Link.InputAction?
    @State private var confirmingClear: Link.ClearRequest?
    @State private var highlightTarget = false
    @State private var forgetting: Invite?
    @State private var clearingDrafts: Invite?
    @State private var recovering: Link.RecoveryRequest?
    @State private var showingCommands = false
    @State private var showingDrafts = false
    @State private var leaving: Link.MenuContext?
    @State private var typing = false
    @State private var composing = false
    @State private var editingDraft = false
    @State private var copying = false
    @State private var immersive = false
    @State private var pressedRow: Int?
    @State private var linesVisible = false
    @State private var browsingHistory = false
    @State private var snapshot = ""
    @FocusState private var draftFocused: Bool
    @Environment(\.dynamicTypeSize) private var typeSize
    @AppStorage("phone.textSize") private var fallbackSize = 14.0
    private var textSize: Double {
        get { link.fontSize(default: fallbackSize) }
        nonmutating set {
            if link.computers.contains(where: { $0.pin == link.activePin }) { link.setFontSize(newValue) }
            else { fallbackSize = newValue }
        }
    }
    @AppStorage(BackgroundPreview.key) private var preview = BackgroundPreview.normal
    @AppStorage("phone.wrap") private var wrap = true

    private var busy: Bool { link.inputSuspended || link.sending || link.switching || voice.active || photoStudio != nil || composing }
    private var terminalTitle: String {
        if isPad { return link.compactSelectedName }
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

    private var connectionDetails: some View {
        VStack(alignment: .leading, spacing: 12) {
            if let host = link.connectionHost {
                Text(link.activeName ?? host)
                    .font(.title2.weight(.medium))
                    .lineLimit(1).minimumScaleFactor(0.6)
                    .accessibilityLabel((link.activeName ?? "电脑地址") + " " + host)
            } else {
                Text("连接电脑").font(.title2.bold())
            }

            if !link.code.isEmpty {
                Text(link.code.prefix(3) + " " + link.code.dropFirst(3))
                    .font(.system(.largeTitle, design: .monospaced, weight: .semibold))
                    .tracking(5).foregroundStyle(Ink.amber)
                    .lineLimit(1).minimumScaleFactor(0.5)
                    .accessibilityLabel(link.code.map(String.init).joined(separator: " "))
            }

            HStack(alignment: .center, spacing: 10) {
                if (link.connected || link.searching) && link.code.isEmpty {
                    ProgressView().controlSize(.small)
                }
                Text(link.status == Link.initialStatus
                     ? "在电脑端打开「终端」菜单，选择「手机连接当前终端」，生成二维码。"
                     : link.status)
                    .foregroundStyle(Ink.muted).lineSpacing(4)
                    .fixedSize(horizontal: false, vertical: true)
            }
            switch link.issue {
            case .localAccess:
                Button("打开 iPhone 设置", systemImage: "gear") {
                    if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
                }
            case .pairing:
                Button("核对后重新扫码", systemImage: "qrcode.viewfinder", action: scan)
            case .network, .service, .timeout:
                if !link.attemptedAddress.isEmpty {
                    Label(link.attemptedAddress, systemImage: link.attemptedTailscale ? "network" : "wifi")
                        .font(.caption.monospaced()).textSelection(.enabled)
                }
            case nil: EmptyView()
            }
            if let origin = link.returnComputer {
                Button("返回「" + link.computerName(origin) + "」", systemImage: "arrow.uturn.backward") {
                    link.switchComputer(origin.pin)
                }.buttonStyle(.bordered)
            }
            if let preferred = link.unavailablePreferred {
                Text("暂时无法连接首选电脑「" + link.computerName(preferred) + "」")
                    .font(.subheadline).foregroundStyle(Ink.amber)
                if link.computers.count > 1 {
                    let options = link.computers.filter { $0.pin != preferred.pin }.map {
                        ComputerOption(pin: $0.pin, label: link.computerName($0) + " · " + $0.address)
                    }
                    StableMenu(state: options) {
                        Menu("临时切换电脑") {
                            ForEach(options, id: \.pin) { item in
                                Button(item.label) { link.switchComputer(item.pin) }
                            }
                        }
                    }.equatable().disabled(busy)
                }
            }
            if let retryAt = link.retryAt {
                TimelineView(.periodic(from: .now, by: 1)) { tick in
                    let left = max(0, Int(ceil(retryAt.timeIntervalSince(tick.date))))
                    Text("\(left) 秒后自动重试").monospacedDigit()
                        .font(.subheadline).foregroundStyle(Ink.amber)
                }
            }
        }
    }

    @ViewBuilder private var projectShortcuts: some View {
        if !link.projectLinks.isEmpty {
            Text("常用项目").font(.caption).foregroundStyle(Ink.muted)
            ForEach(link.projectLinks) { item in
                if let computer = link.computers.first(where: { $0.pin == item.pin }) {
                    HStack {
                        Button {
                            choosingComputer = false
                            link.openProject(item)
                        } label: {
                            Label {
                                VStack(alignment: .leading, spacing: 3) {
                                    Text(item.name + (link.projectLinks.contains { $0.name == item.name && $0.pin == item.pin && $0.id != item.id } ? " · " + String(item.project.prefix(5)) : "")).lineLimit(1)
                                    Text(link.computerName(computer)).font(.caption).foregroundStyle(Ink.muted)
                                }
                            } icon: { Image(systemName: "folder") }
                        }.buttonStyle(.plain).disabled(busy)
                        Spacer()
                        Button { link.toggleShortcut(item) } label: {
                            Image(systemName: "star.fill").foregroundStyle(Ink.amber).frame(width: 44, height: 44)
                        }.buttonStyle(.borderless).accessibilityLabel("取消收藏项目")
                    }
                }
            }.onMove(perform: link.moveProjects)
        }
    }

    @ViewBuilder private var computerRows: some View {
        if !choosingComputer && (link.computers.count > 1 || link.projectLinks.count > 1) {
            Button("调整电脑与项目顺序", systemImage: "arrow.up.arrow.down") { choosingComputer = true }
        }
        projectShortcuts
        Text(link.preferredPin == nil ? "点星标固定启动时连接的电脑" : "启动时只连接星标电脑。离线时可点选其他电脑。")
            .font(.caption).foregroundStyle(Ink.muted)
        let groups: [String] = Array(Set<String>(link.computerGroups.values)).sorted()
        let selected = groups.contains(groupFilter) ? groupFilter : ""
        if !groups.isEmpty {
            Picker("电脑分组", selection: $groupFilter) {
                Text("全部电脑").tag("")
                ForEach(groups, id: \.self) { Text($0).tag($0) }
            }.onChange(of: groups, initial: true) { _, values in
                if !values.contains(groupFilter) { groupFilter = "" }
            }
        }
        let records: [Invite] = link.orderedComputers.filter { selected.isEmpty || link.computerGroups[$0.pin] == selected }
        ForEach(records, id: \.pin) { computer in
            computerRow(computer).moveDisabled(!selected.isEmpty)
        }.onMove { offsets, end in
            if selected.isEmpty { link.moveComputers(from: offsets, to: end) }
        }
        .alert("电脑备注", isPresented: Binding(get: { renamingComputer != nil }, set: { if !$0 { renamingComputer = nil } }), presenting: renamingComputer) { record in
            TextField("留空恢复电脑原名", text: $computerAlias)
            TextField("分组名，留空移出分组", text: $computerGroup)
            Button("保存") {
                link.renameComputer(record, to: computerAlias)
                link.groupComputer(record, name: computerGroup)
                if !groupFilter.isEmpty { groupFilter = link.computerGroups[record.pin] ?? "" }
            }
            Button("取消", role: .cancel) {}
        } message: { record in Text(record.title + " · " + record.address + "，仅在本机显示。") }
    }

    private func computerRow(_ computer: Invite) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack {
                Button {
                    choosingComputer = false
                    link.switchComputer(computer.pin)
                } label: {
                    let row = typeSize.isAccessibilitySize ? AnyLayout(VStackLayout(alignment: .leading)) : AnyLayout(HStackLayout(spacing: 8))
                    row {
                        if !typeSize.isAccessibilitySize { Image(systemName: "desktopcomputer").foregroundStyle(Ink.muted) }
                        VStack(alignment: .leading, spacing: 3) {
                            Text(link.computerName(computer)).foregroundStyle(.white).lineLimit(1)
                            Text((link.online[computer.pin] ?? computer).address)
                                .font(.caption.monospaced()).foregroundStyle(Ink.muted)
                        }
                        if !typeSize.isAccessibilitySize { Spacer(minLength: 0) }
                        TimelineView(.periodic(from: .now, by: 15)) { tick in
                            Text(link.computerStatus(computer, now: tick.date)).font(.caption).lineLimit(2)
                        }
                            .foregroundStyle(link.online[computer.pin] != nil || (link.activePin == computer.pin && link.screen != nil)
                                             ? Ink.live : Ink.muted)
                    }.frame(minHeight: 48).contentShape(Rectangle())
                }.buttonStyle(.plain).disabled(busy).layoutPriority(1)
                Button {
                    link.prefer(link.preferredPin == computer.pin ? nil : computer.pin)
                } label: {
                    Image(systemName: link.preferredPin == computer.pin ? "star.fill" : "star")
                        .frame(width: 36, height: 44)
                }.buttonStyle(.borderless)
                    .accessibilityLabel(link.preferredPin == computer.pin ? "取消首选电脑" : "设为首选电脑")
                Button {
                    computerGroup = link.computerGroups[computer.pin] ?? ""
                    computerAlias = link.computerAlias(computer)
                    renamingComputer = computer
                } label: { Image(systemName: "pencil").frame(width: 40, height: 44) }
                .buttonStyle(.borderless).accessibilityLabel("电脑备注")
            }
            if let date = link.lastConnected[computer.pin] {
                let prefix = link.computerGroups[computer.pin].map { $0 + " · " } ?? ""
                let time = date.formatted(date: .abbreviated, time: .shortened)
                Text(prefix + "上次连接 " + time)
                    .font(.caption).foregroundStyle(Ink.muted).padding(.leading, 36)
            } else if let group = link.computerGroups[computer.pin] {
                Text(group).font(.caption).foregroundStyle(Ink.muted).padding(.leading, 36)
            }
            if let summary = link.summary(for: computer) {
                VStack(alignment: .leading, spacing: 3) {
                    if summary.waiting + summary.failed > 0 {
                        Button { openAttention(computer.pin) } label: {
                            Label(summary.label, systemImage: "chevron.right.circle")
                                .frame(minHeight: 34).contentShape(Rectangle())
                        }.buttonStyle(.borderless).foregroundStyle(Ink.amber).disabled(busy)
                    } else { Text(summary.label) }
                    if computer.pin == link.activePin && link.screen != nil {
                        Text("实时")
                    } else if let date = link.summaryDates[computer.pin] {
                        HStack(spacing: 4) {
                            TimelineView(.periodic(from: .now, by: 15)) { tick in
                                Text((link.staleSummary(computer.pin, at: tick.date) ? "已过期 · " : "") +
                                     link.summaryAge(date, now: tick.date))
                            }
                        }
                    }
                }.font(.caption).foregroundStyle(Ink.muted).padding(.leading, 36)
            }
        }
    }

    private var computerPicker: some View {
        NavigationStack {
            List { computerRows }
                .navigationTitle("已配对的电脑").navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .cancellationAction) {
                        Button("关闭") { choosingComputer = false }
                    }
                    ToolbarItem(placement: .topBarTrailing) {
                        EditButton().accessibilityLabel("调整电脑和项目顺序")
                    }
                    ToolbarItem(placement: .primaryAction) {
                        Button("刷新", systemImage: "arrow.clockwise", action: link.refreshComputers)
                            .disabled(link.searching)
                    }
                }
                .task(id: phase) { await watchComputers() }.onDisappear { link.stopPolling() }
        }.presentationDetents(link.projectLinks.isEmpty && link.computers.count < 3 ? [.medium, .large] : [.large])
    }

    private func favoriteButton(_ project: Project) -> some View {
        let pinned = link.isFavorite(project)
        return Button {
            link.toggleFavorite(project)
        } label: {
            Image(systemName: pinned ? "star.fill" : "star")
                .foregroundStyle(pinned ? Ink.amber : Ink.muted)
                .frame(width: 44, height: 44)
        }
        .buttonStyle(.borderless)
        .accessibilityLabel(pinned ? "取消收藏" : "收藏项目")
    }

    @State private var allRecents = false
    @AppStorage("phone.grouping") private var grouping = "window"

    @ViewBuilder private func copyActions(_ pane: Pane) -> some View {
        let origin = link.menuContext
        if !pane.project.isEmpty {
            Button("复制项目名称", systemImage: "doc.on.doc") {
                guard link.acceptsPane(pane, from: origin) else { return }
                UIPasteboard.general.setItems([["public.utf8-plain-text": pane.project]], options: [.localOnly: true])
            }
        }
        if link.projectPath(pane) != nil {
            Button("复制已授权的项目路径", systemImage: "folder") {
                guard link.acceptsPane(pane, from: origin), let path = link.projectPath(pane) else { return }
                UIPasteboard.general.setItems([["public.utf8-plain-text": path]], options: [.localOnly: true])
            }
        }
    }

    private func paneMenuState(_ pane: Pane) -> PaneMenuState {
        let shortcut = link.shortcut(for: pane)
        return PaneMenuState(origin: link.menuContext, session: pane.session, id: pane.id,
            project: pane.project, folder: pane.launchFolder, shortcut: shortcut,
            saved: shortcut.map { item in link.projectLinks.contains { $0.id == item.id } } ?? false,
            pinned: link.pinned(pane), current: pane.id == link.target, busy: busy,
            locate: link.canLocate && link.control, copyPath: link.projectPath(pane) != nil,
            launchWindow: launchBlocker == nil ? link.sharedWindows.first { window in
                window.id == pane.windowID && !window.project.isEmpty && link.projects.contains { $0.id == window.project }
            } : nil)
    }

    private func paneActions(_ pane: Pane, state: PaneMenuState) -> some View {
        let shortcut = state.shortcut
        return StableMenu(state: state) {
            if let window = state.launchWindow {
                Button("在此窗口新建终端", systemImage: "plus") {
                    guard link.acceptsPane(pane, from: state.origin), launchBlocker == nil,
                          link.sharedWindows.contains(window) else { return }
                    windowChoice = (window, state.origin)
                }
            }
            copyActions(pane)
            Button(state.pinned ? "取消收藏" : "收藏置顶", systemImage: state.pinned ? "star.slash" : "star") {
                guard link.acceptsPane(pane, from: state.origin), link.pinned(pane) == state.pinned else { return }
                link.togglePin(pane)
            }
            if let shortcut {
                Button(state.saved ? "取消收藏此电脑的项目" : "收藏此电脑的项目", systemImage: "folder.badge.plus") {
                    guard link.acceptsPane(pane, from: state.origin) else { return }
                    link.toggleShortcut(shortcut)
                }
            }
            Button("编辑终端备注", systemImage: "pencil") {
                guard link.acceptsPane(pane, from: state.origin) else { return }
                paneAlias = link.alias(pane)
                renamePane = (pane, link.menuContext)
            }
            if !state.current {
                Button("切换到此终端", systemImage: "terminal") {
                    guard link.acceptsPane(pane, from: state.origin) else { return }
                    choosingPane = false
                    link.choose(pane)
                }.disabled(busy)
            }
            if state.locate {
                Button(state.current ? "在电脑上定位" : "切换并在电脑上定位", systemImage: "scope") {
                    guard link.acceptsPane(pane, from: state.origin) else { return }
                    choosingPane = false
                    link.choose(pane, locateOnDesktop: true)
                }.disabled(busy)
            }
        }.equatable()
    }

    private func peekButton<Label: View>(_ pane: Pane, isPaneSwitch: Bool = false, action: @escaping () -> Void,
                                                @ViewBuilder label: () -> Label) -> some View {
        Button(action: action, label: label)
            .overlay {
                if !busy {
                    PeekTouch(link: link, pane: pane, tap: action, isPaneSwitch: isPaneSwitch)
                        .id(pane.session).accessibilityHidden(true)
                }
            }
            .disabled(busy).accessibilityHint("轻点进入，长按预览，松开返回")
    }

    @ViewBuilder private var unreadMark: some View {
        if docked {
            Circle().fill(.yellow).frame(width: 8, height: 8)
                .accessibilityElement().accessibilityLabel("新输出")
        } else {
            Text("新输出").foregroundStyle(Color.yellow)
        }
    }

    private func paneRow(_ pane: Pane, titles: Link.PaneTitles, group: String = "", recent: Bool = false, single: Bool = false, child: Bool = false) -> some View {
        let selected = pane.id == link.target && !link.missingSession
        let state = paneMenuState(pane)
        let signal = link.signal(for: pane)
        let activity = signal == .failed && pane.state != "failed" ? "触发告警" : pane.activity
        let pinned = state.pinned
        let window = link.sharedWindows.first { $0.id == pane.windowID }
        let projectFirst = single || recent || grouping == "all" || pinned
        let row: (title: String, subtitle: String) = child
            ? (titles.windowRows[pane.id] ?? titles.listTitle(pane), "")
            : titles.row(pane, projectFirst: projectFirst, group: group, window: window, single: single)
        let expanded = typeSize.isAccessibilitySize
        let status = HStack(spacing: 5) {
            if pane.unread { unreadMark }
            if let activity {
                Text(activity).foregroundStyle(signal.map { Color(uiColor: $0.color) } ?? Ink.muted)
            }
        }.font(.caption).fixedSize(horizontal: !expanded, vertical: true)
        return HStack(spacing: 4) {
            peekButton(pane) {
                guard link.acceptsPane(pane, from: state.origin) else { return }
                choosingPane = false
                if docked { searchingSidebar = false }
                link.choose(pane)
            } label: {
                HStack(spacing: docked ? 6 : 12) {
                    Image(systemName: selected ? "checkmark.circle.fill" : recent ? "clock" : pinned ? "star.fill" : "terminal")
                        .font(.body).frame(width: 24)
                        .foregroundStyle(selected ? Ink.live : pinned ? Ink.amber : Ink.muted)
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(spacing: 6) {
                            Text(row.title)
                                .font(docked ? .subheadline.weight(selected ? .semibold : .regular) : (child ? .body : .body.weight(.medium))).foregroundStyle(.primary)
                                .lineLimit(expanded ? nil : (projectFirst ? 2 : 1)).truncationMode(.middle)
                            if row.subtitle.isEmpty && !expanded {
                                Spacer(minLength: 0)
                                status
                            }
                        }
                        if !row.subtitle.isEmpty {
                            HStack(spacing: 6) {
                                Text(row.subtitle).font(docked ? .caption : .subheadline).foregroundStyle(.secondary)
                                    .lineLimit(expanded ? nil : 1).truncationMode(.middle)
                                if !expanded {
                                    Spacer(minLength: 0)
                                    status
                                }
                            }
                        }
                        if expanded { status }
                        if let excerpt = link.outputMatch(pane, query: paneQuery) {
                            Text((pane.id == link.target ? "当前画面 · " : "上次查看 · ") + excerpt)
                                .font(.caption.monospaced()).lineLimit(2).foregroundStyle(Ink.muted)
                        }
                        if let status = pane.inputStatus {
                            Label(status, systemImage: "keyboard").font(.caption).foregroundStyle(Ink.amber)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .multilineTextAlignment(.leading)
                }.frame(minHeight: 44).contentShape(Rectangle())
            }.buttonStyle(.plain).disabled(busy)
                .accessibilityAddTraits(selected ? .isSelected : [])
            Button { paneOptions = (pane, state, pane.name) } label: {
                Image(systemName: "ellipsis").font(.body.bold()).foregroundStyle(Ink.muted)
                    .frame(width: 44, height: 44).contentShape(Rectangle())
            }.buttonStyle(.borderless).accessibilityLabel("更多操作")
        }
        .listRowBackground(docked && selected ? Ink.amber.opacity(0.16) : nil)
        .listRowInsets(docked
            ? EdgeInsets(top: 3, leading: child ? 24 : 10, bottom: 3, trailing: 2)
            : EdgeInsets(top: child ? 2 : 8, leading: child ? 30 : 16, bottom: child ? 2 : 8, trailing: 6))
    }

    @ViewBuilder
    private func paneSection(_ group: PaneGroup, titles: Link.PaneTitles) -> some View {
        let searching = !paneQuery.isEmpty || filter != .all
        let window = grouping == "window" ? link.sharedWindows.first { $0.id == group.id } : nil
        let folded = !searching && link.foldedGroup(group.id, mode: grouping)
        let card = grouping == "window" && titles.isMultiWindow(group.id)
        let heading = HStack {
            Button { link.toggleGroup(group.id, mode: grouping) } label: {
                HStack(spacing: docked ? 5 : (card ? 12 : 8)) {
                    Image(systemName: folded ? "chevron.right" : "chevron.down")
                        .font(.caption.bold()).frame(width: card ? 24 : 14).foregroundStyle(.secondary)
                    Text(group.title)
                        .font(card && !docked ? .body.weight(.semibold) : .subheadline.weight(.semibold))
                        .lineLimit(card ? (typeSize.isAccessibilitySize ? nil : 2) : 1).truncationMode(.middle)
                    Spacer(minLength: 0)
                    if card && folded && group.panes.contains(where: { $0.unread }) {
                        unreadMark.font(.caption).fixedSize()
                    }
                    Text(String(group.panes.count)).font(.caption.monospacedDigit())
                        .foregroundStyle(.secondary).padding(.horizontal, 8).padding(.vertical, 3)
                        .background(.quaternary, in: Capsule())
                }
                .frame(minHeight: card ? 44 : nil)
                .textCase(nil).foregroundStyle(.primary).contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(searching || !link.computers.contains { $0.pin == link.activePin })
            if let window, !window.project.isEmpty, launchBlocker == nil {
                Button {
                    windowChoice = (window, link.menuContext)
                } label: {
                    Image(systemName: "plus.circle").frame(width: 44, height: 44)
                }
                .buttonStyle(.borderless)
                .accessibilityLabel("在此窗口新建终端")
            }
        }
        if card {
            heading
                .frame(minHeight: 44)
                .listRowInsets(EdgeInsets(top: 2, leading: docked ? 10 : 16, bottom: 2, trailing: docked ? 2 : 6))
            if !folded {
                ForEach(group.panes) { pane in
                    paneRow(pane, titles: titles, child: true)
                }
            }
        } else {
            Section {
                if !folded {
                    ForEach(group.panes) { pane in paneRow(pane, titles: titles, group: group.title) }
                }
            } header: { heading }
        }
    }

    @ViewBuilder
    private func paneSections(_ groups: [PaneGroup], titles: Link.PaneTitles) -> some View {
        if grouping == "window" {
            let windows = groups.filter(titles.isWindow)
            ForEach(groups.filter { !titles.isWindow($0) }) { group in
                paneSection(group, titles: titles)
            }
            if !windows.isEmpty {
                Section("窗口") {
                    ForEach(windows) { group in
                        if titles.isMultiWindow(group.id) {
                            paneSection(group, titles: titles)
                        } else if let pane = group.panes.first {
                            paneRow(pane, titles: titles, group: group.title, single: true)
                        }
                    }
                }
            }
        } else {
            ForEach(groups) { group in paneSection(group, titles: titles) }
        }
    }

    private func manageBackground(_ kind: String, _ session: Project, _ origin: Link.MenuContext) {
        guard link.acceptsMenu(origin, allowed: !busy && link.frozen == nil && link.backgroundSessions.contains(session) && link.allowsBackground(kind, session.id))
        else { return }
        _ = link.create(kind, project: session.id)
    }

    @ViewBuilder private var backgroundSection: some View {
        let sessions = link.backgroundSessions.filter { !link.readOnly || link.allowsBackground("preview", $0.id) }
        if !sessions.isEmpty {
            Section("后台终端") {
                ForEach(sessions) { session in
                    Button {
                        backgroundChoice = (session, link.menuContext)
                    } label: {
                        HStack {
                            VStack(alignment: .leading, spacing: 4) {
                                Text(session.name).lineLimit(2).multilineTextAlignment(.leading)
                                let details = link.backgroundDetails(session.id)
                                if !details.isEmpty {
                                    Text(details).font(.caption).monospacedDigit().foregroundStyle(.secondary)
                                }
                            }
                            Spacer()
                            Image(systemName: "ellipsis.circle")
                        }
                    }.disabled(busy || link.frozen != nil)
                    .accessibilityLabel(session.name)
                    .accessibilityValue(link.backgroundDetails(session.id))
                }
            }
        }
    }

    private var backgroundPreviewSheet: some View {
        NavigationStack {
            ScrollView([.horizontal, .vertical]) {
                Text(verbatim: link.backgroundPreview?.text ?? "")
                    .font(.system(.footnote, design: .monospaced))
                    .textSelection(.enabled).padding()
            }
            .navigationTitle("只读预览")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("完成") { link.backgroundPreview = nil } }
        }
    }

    private var inactiveWindows: [SharedWindow] {
        guard link.projectFilter == nil, filter == .all || filter == .idle else { return [] }
        let active = Set(link.panes.map(\.windowID))
        let query = paneQuery.trimmingCharacters(in: .whitespacesAndNewlines)
        return link.sharedWindows.filter {
            !active.contains($0.id) && (query.isEmpty || $0.title.localizedStandardContains(query))
        }
    }

    private func codexPicker(_ destination: CodexDestination) -> some View {
        CodexPicker(link: link, destination: destination) { profile in
            guard link.acceptsMenu(destination.origin, allowed: launchBlocker == nil && link.projects.contains(destination.project)),
                  link.create("codex", project: destination.project.id, window: destination.window, profile: profile) else { return }
            projectCodex = nil
            windowCodex = nil
            creating = false
            choosingPane = false
        }
    }

    private func startInWindow(_ kind: String, _ window: SharedWindow, _ origin: Link.MenuContext) {
        guard link.acceptsMenu(origin, allowed: launchBlocker == nil && link.sharedWindows.contains(window)),
              link.create(kind, project: window.project, window: window) else { return }
        choosingPane = false
    }

    private func windowRow(_ window: SharedWindow) -> some View {
        let authorized = !window.project.isEmpty && link.projects.contains { $0.id == window.project }
        return Button {
            windowChoice = (window, link.menuContext)
        } label: {
            HStack(spacing: 12) {
                Image(systemName: "macwindow").foregroundStyle(Ink.muted)
                Text(window.title).multilineTextAlignment(.leading)
                Spacer()
                if link.readOnly || link.temporaryReadOnly {
                    Text("只读").foregroundStyle(.secondary)
                } else if !authorized {
                    Text("待授权").foregroundStyle(.secondary)
                } else {
                    Image(systemName: "plus.circle").foregroundStyle(Ink.amber)
                }
            }.frame(minHeight: 44).contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!authorized || launchBlocker != nil)
        .accessibilityIdentifier("window.start." + window.id)
    }

    private func paneList(_ titles: Link.PaneTitles) -> some View {
        List {
            if link.missingSession {
                Text("上次的终端已结束或不再共享，请重新选择。同名终端也需要确认。").foregroundStyle(Ink.amber)
            }
            if let filter = link.projectFilter {
                Button("项目 · " + filter.name + "（显示全部）", systemImage: "xmark.circle") {
                    link.clearProjectFilter()
                }
            }
            Picker("分组", selection: $grouping) {
                Text("窗口").tag("window")
                Text("项目").tag("project")
                Text("全部").tag("all")
            }.pickerStyle(.segmented)
            Picker("状态", selection: $filter) {
                ForEach(Link.PaneFilter.allCases, id: \.self) { value in Text(value.rawValue).tag(value) }
            }
            backgroundSection
            if !link.readOnly && !link.projects.isEmpty {
                let label = Label("新建终端", systemImage: "plus").foregroundStyle(Ink.amber)
                Group {
                    if docked { Button { creating = true } label: { label } }
                    else { NavigationLink { projectChooser } label: { label } }
                }.accessibilityIdentifier("pane.newTerminal")
            }
            if docked && !link.readOnly {
                Button("快捷命令", systemImage: "bolt.fill") {
                    typing = false
                    showingCommands = true
                }.disabled(busy || link.composerContext == nil)
                    .accessibilityIdentifier("sidebar.presets")
            }
            if filter == .all && link.projectFilter == nil && paneQuery.isEmpty && !link.recentPanes.isEmpty {
                Section("最近使用") {
                    ForEach(link.recentPanes.prefix(allRecents ? 8 : 3)) { pane in
                        paneRow(pane, titles: titles, recent: true)
                    }
                    if link.recentPanes.count > 3 {
                        Button(allRecents ? "收起" : "显示更多最近使用的终端") { allRecents.toggle() }
                    }
                }
            }
            let groups = link.paneGroups(paneQuery, by: grouping, filter: filter, titles: titles)
            let inactive = inactiveWindows
            if groups.isEmpty && inactive.isEmpty {
                Text(paneQuery.isEmpty && filter == .all ? (link.projectFilter == nil ? "暂无共享终端" : "该项目暂无共享终端") : "没有匹配的终端").foregroundStyle(Ink.muted)
            }
            paneSections(groups, titles: titles)
            if !inactive.isEmpty {
                Section {
                    ForEach(inactive) { window in windowRow(window) }
                } header: {
                    Text("暂无共享终端的窗口 · \(inactive.count)")
                } footer: {
                    if !link.readOnly && inactive.contains(where: { $0.project.isEmpty }) {
                        Text("在电脑「共享与权限」允许启动并授权窗口目录后，即可在对应窗口新建终端。")
                    }
                }
            }
        }
    }

    private var launchBlocker: String? {
        if link.frozen != nil { return "正在阅读历史，请先回到实时画面再新建终端。" }
        if link.readOnly { return "手机处于只读模式，请先关闭只读模式。" }
        if busy { return "当前操作尚未完成，请稍后再试。" }
        if link.projects.isEmpty || (!link.control && !link.waitingForTerminal) {
            return "请在电脑端「共享与权限」中允许从手机新建终端或启动 Codex，并添加项目目录。"
        }
        return nil
    }

    private func launchProject(_ kind: String, project: Project, origin: Link.MenuContext) {
        guard link.acceptsMenu(origin, allowed: launchBlocker == nil && link.projects.contains(project)),
              link.create(kind, project: project.id) else { return }
        creating = false
        choosingPane = false
    }

    private var projectChooser: some View {
        List {
            if let reason = launchBlocker {
                Text(reason).font(.subheadline).foregroundStyle(Ink.amber)
            }
            ForEach(link.orderedProjects) { project in
                HStack(spacing: 8) {
                    Button {
                        launchChoice = (project, link.menuContext)
                    } label: {
                        HStack(spacing: 12) {
                            Image(systemName: "folder").foregroundStyle(Ink.amber)
                            VStack(alignment: .leading, spacing: 3) {
                                Text((project.name as NSString).lastPathComponent)
                                    .font(.body.weight(.medium)).lineLimit(2)
                                Text(project.name).font(.caption).foregroundStyle(.secondary)
                                    .lineLimit(1).truncationMode(.middle)
                            }
                        }
                        .multilineTextAlignment(.leading)
                        .frame(maxWidth: .infinity, minHeight: 48, alignment: .leading)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain).disabled(launchBlocker != nil)
                    .accessibilityIdentifier("launch.project." + project.id)
                    favoriteButton(project)
                }
            }
        }
        .navigationTitle("选择项目").navigationBarTitleDisplayMode(.inline)
        .safeAreaInset(edge: .bottom) { menuWarning }
        .sheet(item: $projectCodex) { codexPicker($0) }
        .confirmationDialog(launchChoice?.project.name ?? "", isPresented: Binding(
            get: { launchChoice != nil }, set: { if !$0 { launchChoice = nil } }
        ), titleVisibility: .visible, presenting: launchChoice) { choice in
            Button("新建终端", systemImage: "terminal") {
                launchProject("shell", project: choice.project, origin: choice.origin)
            }
            Button("启动 Codex", systemImage: "play.circle") {
                if link.codexProfiles.isEmpty {
                    launchProject("codex", project: choice.project, origin: choice.origin)
                } else {
                    projectCodex = CodexDestination(project: choice.project, window: nil, origin: choice.origin)
                }
            }
            Button("取消", role: .cancel) {}
        }
    }

    private var sharedItems: some View {
        let titles = link.paneTitles
        return NavigationStack {
            Group {
                if docked {
                    paneList(titles).listStyle(.plain)
                        .searchable(text: $paneQuery, isPresented: $searchingSidebar,
                                    placement: .navigationBarDrawer(displayMode: .always), prompt: "搜索终端或输出")
                        .onChange(of: searchingSidebar) { _, active in if active { typing = false } }
                        .onDisappear { searchingSidebar = false }
                } else {
                    paneList(titles)
                        .safeAreaInset(edge: .bottom, spacing: 0) { menuWarning }
                        .searchable(text: $paneQuery, prompt: "搜索终端、项目或已看过的输出")
                }
            }
            .sheet(item: $link.backgroundPreview) { _ in backgroundPreviewSheet }
            .sheet(item: $windowCodex) { codexPicker($0) }
            .confirmationDialog(windowChoice?.window.title ?? "", isPresented: Binding(
                get: { windowChoice != nil }, set: { if !$0 { windowChoice = nil } }
            ), titleVisibility: .visible, presenting: windowChoice) { choice in
                Button("新建终端", systemImage: "terminal") {
                    startInWindow("shell", choice.window, choice.origin)
                }
                Button("启动 Codex", systemImage: "play.circle") {
                    if link.codexProfiles.isEmpty {
                        startInWindow("codex", choice.window, choice.origin)
                    } else if let project = link.projects.first(where: { $0.id == choice.window.project }) {
                        windowCodex = CodexDestination(project: project, window: choice.window, origin: choice.origin)
                    }
                }
                Button("取消", role: .cancel) {}
            }
            .confirmationDialog(backgroundChoice?.project.name ?? "", isPresented: Binding(
                get: { backgroundChoice != nil }, set: { if !$0 { backgroundChoice = nil } }
            ), titleVisibility: .visible, presenting: backgroundChoice) { choice in
                if link.allowsBackground("preview", choice.project.id) {
                    Button("只读预览") { manageBackground("preview", choice.project, choice.origin) }
                }
                if link.allowsBackground("attach", choice.project.id) {
                    Button("接管") { manageBackground("attach", choice.project, choice.origin) }
                }
                if link.allowsBackground("extend", choice.project.id) {
                    Button("续时 2 小时") { manageBackground("extend", choice.project, choice.origin) }
                }
                if link.allowsBackground("end", choice.project.id) {
                    Button("结束…", role: .destructive) { endingBackground = choice }
                }
                Button("取消", role: .cancel) {}
            }
            .alert(endingBackground?.project.name ?? "", isPresented: Binding(
                get: { endingBackground != nil }, set: { if !$0 { endingBackground = nil } }
            ), presenting: endingBackground) { choice in
                Button("结束终端及其进程", role: .destructive) {
                    manageBackground("end", choice.project, choice.origin)
                }
                Button("取消", role: .cancel) {}
            } message: { _ in Text("未保存的工作可能丢失。") }
            .confirmationDialog(paneOptions?.title ?? "", isPresented: Binding(
                get: { paneOptions != nil }, set: { if !$0 { paneOptions = nil } }
            ), titleVisibility: .visible, presenting: paneOptions) { option in
                paneActions(option.pane, state: option.state)
                Button("取消", role: .cancel) {}
            }
            .alert("终端备注", isPresented: Binding(get: { renamePane != nil }, set: { if !$0 { renamePane = nil } }), presenting: renamePane) { request in
                TextField("留空恢复原名", text: $paneAlias)
                Button("保存") {
                    guard link.acceptsPane(request.pane, from: request.origin) else { return }
                    link.rename(request.pane, to: paneAlias)
                }
                Button("取消", role: .cancel) {}
            } message: { _ in Text("仅在本机显示，最多 60 个字。") }
            .navigationTitle("项目与终端").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .principal) {
                    VStack(spacing: 1) {
                        Text("项目与终端").font(.headline)
                        if let name = link.activeName {
                            Text(name).font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                        }
                    }
                }
                if !docked { ToolbarItem(placement: .confirmationAction) { Button("完成") { choosingPane = false } } }
            }
        }.overlay { if !docked { PeekCard(link: link) } }
    }

    private var routeMetrics: some View {
        let window = link.heartbeats
        return Section("当前连接") {
            LabeledContent("线路", value: link.currentRouteLabel)
            if let ms = link.latency {
                LabeledContent("手机与电脑往返", value: "\(ms) ms")
                LabeledContent("手机收到回复后等待处理", value: "\(link.heartbeatDeliveryMS) ms")
            }
            if link.relayHops.count == 2 {
                LabeledContent("手机 ↔ 中继", value: "\(link.relayHops[0]) ms")
                LabeledContent("中继 ↔ 电脑", value: "\(link.relayHops[1]) ms")
                Text("分段数据来自 Linux 的 TCP 平滑往返时间，与应用心跳分别采样。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let typical = window.median {
                RouteHistory(samples: window.samples)
                Text("最近 \(window.samples.count) 次心跳 · 中位 \(typical) ms · 波动 \(window.jitter) ms · 超时 \(window.missing) 次")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private func relaySection(_ record: Invite) -> some View {
        Section {
            Picker("线路", selection: Binding(get: { record.preferredRoute ?? "" },
                                              set: { link.chooseRoute($0.isEmpty ? nil : $0) })) {
                Text("自动选择").tag("")
                ForEach(record.routes, id: \.self) { host in
                    Text(host == record.host ? "电脑原地址" : "中继 · " + host).tag(host)
                }
            }.disabled(!link.canChangeRoute || link.testingRoutes)
            if !link.routeReason.isEmpty { Text(link.routeReason).font(.caption).foregroundStyle(.secondary) }
            ForEach(record.routes, id: \.self) { host in
                HStack {
                    if link.currentRoute == host {
                        Image(systemName: "checkmark.circle.fill").foregroundStyle(.green).accessibilityLabel("当前线路")
                    }
                    Text(host).font(.caption.monospaced()).textSelection(.enabled)
                    Spacer()
                    if let time = link.routeTimes[host] {
                        Text(time < 0 ? "未连通" : "\(time) ms").monospacedDigit()
                    }
                }
            }
            Button(link.testingRoutes ? "正在测速…" : "重新测速", systemImage: "speedometer") {
                link.testRoutes()
            }.disabled(link.testingRoutes || link.validatingRoute || link.searching || link.checking)
        } header: {
            Text("中继与线路")
        } footer: {
            Text("显示加密握手耗时。自动选择会在重连时比较线路，网络变慢或切换时复测。切换前先验证新线路。手动固定后只使用所选地址。输入中会延后自动测速。")
        }
    }

    private var incidentLog: some View {
        NavigationStack {
            List {
                if let record = link.saved, record.pin == link.activePin {
                    Section(link.computerName(record)) {
                        Button(link.checking ? "正在检查…" : "一键连接自检", systemImage: "checkmark.shield") {
                            link.checkConnection()
                        }.disabled(link.checking)
                        if !link.checkResult.isEmpty {
                            Text(link.checkResult).font(.subheadline)
                            switch link.checkRemedy {
                            case .settings:
                                Button("打开本地网络设置") {
                                    if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
                                }
                            case .identity, .network:
                                Button("重新检查共享", action: link.checkConnection)
                                if !link.connected && !link.autoRetry {
                                    Button("核对地址后手动连接") { showingIncidents = false; enteringAddress = true }
                                }
                            case nil:
                                if !link.connected && !link.autoRetry {
                                    Button("连接此电脑") { showingIncidents = false; link.reconnect() }
                                }
                            }
                        }
                    }
                }
                if link.screen != nil { routeMetrics }
                if let record = link.saved, record.pin == link.activePin, record.routes.count > 1 {
                    relaySection(record)
                }
                Section("最近一次连接 · 应用数据量") {
                    TimelineView(.periodic(from: .now, by: 2)) { _ in
                        let up = ByteCountFormatter.string(fromByteCount: Int64(link.txBytes), countStyle: .file)
                        let down = ByteCountFormatter.string(fromByteCount: Int64(link.rxBytes), countStyle: .file)
                        Text("发送 \(up) · 接收 \(down)").monospacedDigit()
                    }
                }
                Section {
                    ForEach(link.incidents) { incident in
                        VStack(alignment: .leading, spacing: 5) {
                            Text(incident.cause.rawValue).font(.headline)
                            if let id = incident.connectionID { Text(id).font(.caption.monospaced()) }
                            HStack {
                                if let ms = incident.lastLatency { Text("上次心跳 \(ms) ms") }
                                Text("重试 \(incident.retries) 次")
                            }.font(.caption).foregroundStyle(.secondary)
                            if let record = link.computers.first(where: { $0.pin == incident.pin }) {
                                Text(link.computerName(record)).lineLimit(1).truncationMode(.middle)
                            }
                            HStack {
                                Text(incident.date, style: .time)
                                Spacer()
                                if let duration = incident.seconds {
                                    Text(String(format: "%.1f 秒后恢复", duration))
                                } else { Text("尚未重连") }
                            }.font(.caption).foregroundStyle(.secondary)
                        }
                    }
                } footer: {
                    Text("仅在本次运行中保留最近 8 次异常，不记录命令和终端内容。")
                }
                if !link.incidents.isEmpty || !link.connectionEvents.isEmpty {
                    Section("网络与应用状态 · 最近 24 条") {
                        ForEach(link.connectionEvents) { event in
                            VStack(alignment: .leading) {
                                Text(event.detail)
                                if let id = event.connectionID { Text(id).font(.caption.monospaced()) }
                                HStack {
                                    if let computer = link.computers.first(where: { $0.pin == event.pin }) {
                                        Text(link.computerName(computer)).lineLimit(1)
                                    }
                                    Spacer()
                                    Text(event.date, format: .dateTime.hour().minute().second())
                                }.font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                    Section {
                        ShareLink(item: link.connectionReport) {
                            Label("导出脱敏连接诊断", systemImage: "square.and.arrow.up")
                        }
                        Button("清空记录", role: .destructive) { link.clearIncidents() }
                    } footer: {
                        Text("可用连接编号核对电脑端记录。导出不含设备名、地址、配对信息或终端内容。")
                    }
                }
                Section("本机版本") {
                    let info = Bundle.main.infoDictionary ?? [:]
                    LabeledContent("版本", value: info["CFBundleShortVersionString"] as? String ?? "开发版")
                    if let build = info["StellarBuildTime"] as? String {
                        LabeledContent("构建时间", value: build)
                    }
                    if let revision = info["StellarRevision"] as? String {
                        LabeledContent("Git 提交", value: revision).textSelection(.enabled)
                    }
                }
            }
            .onDisappear { link.cancelCheck() }
            .navigationTitle("连接诊断").navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("完成") { showingIncidents = false } }
        }
    }

    private var connectionPage: some View {
        GeometryReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: 24) {
                    HStack(spacing: 8) {
                        HStack(spacing: 2) {
                            Image(systemName: "chevron.right").font(.headline.bold())
                            Capsule().fill(Ink.amber).frame(width: 13, height: 3).offset(y: 7)
                        }.accessibilityHidden(true)
                        Text("Stellar Terminal").font(.headline)
                        Spacer(minLength: 0)
                        if link.connected || link.autoRetry {
                            Button("取消") { link.disconnect() }.frame(minWidth: 44, minHeight: 44)
                        } else if let selected = link.saved {
                            Menu {
                                Button("草稿箱", systemImage: "tray") { showingDrafts = true }
                                Button("清除此电脑的全部草稿", systemImage: "eraser", role: .destructive) { clearingDrafts = selected }
                                Button("移除本机配对", systemImage: "trash", role: .destructive) { forgetting = selected }
                            } label: { Image(systemName: "ellipsis.circle").frame(width: 44, height: 44) }
                                .accessibilityLabel("配对设置")
                        }
                    }.frame(minHeight: 44)

                    connectionDetails.padding(.top, landscape || link.saved != nil ? 0 : proxy.size.height * 0.19)
                    if link.saved != nil || !link.incidents.isEmpty || !link.connectionEvents.isEmpty {
                        Button("连接诊断", systemImage: "waveform.path.ecg") { showingIncidents = true }
                    }
                    if !link.computers.isEmpty && link.code.isEmpty {
                        VStack(spacing: 10) {
                            HStack {
                                Text("已配对的电脑").font(.subheadline).foregroundStyle(Ink.muted)
                                Spacer()
                                Button("刷新", systemImage: "arrow.clockwise", action: link.refreshComputers)
                                    .labelStyle(.iconOnly).frame(width: 44, height: 44)
                                    .disabled(link.searching || link.connected)
                            }
                            computerRows
                        }.task(id: phase) { await watchComputers() }.onDisappear { link.stopPolling() }
                    }
                    if !link.connected {
                        if !link.draft.isEmpty {
                            VStack(alignment: .leading, spacing: 6) {
                                Text("保留的草稿").foregroundStyle(Ink.muted)
                                Text(link.draft).lineLimit(3).textSelection(.enabled)
                                Button("清除草稿", role: .destructive) { confirmingClear = link.clearRequest }
                            }.font(.callout)
                        }
                        VStack(spacing: 6) {
                            Button {
                                if link.saved == nil { scan() } else { link.reconnect() }
                            } label: {
                                Label(link.saved == nil ? "扫码连接" : (link.retryAt == nil ? "重新连接" : "立即重试"),
                                      systemImage: link.saved == nil ? "qrcode.viewfinder" : "arrow.clockwise")
                                    .font(.headline).frame(maxWidth: .infinity, minHeight: 50)
                                    .background(Ink.amber, in: RoundedRectangle(cornerRadius: 12))
                                    .foregroundStyle(Ink.canvas)
                            }.buttonStyle(.plain)
                            if link.canTryOtherRoutes {
                                Button("仅本次自动选路", systemImage: "arrow.triangle.branch", action: link.tryOtherRoutesOnce)
                                    .frame(minHeight: 44)
                                    .accessibilityHint("保留固定线路，下次重连时使用")
                            }
                            if link.saved != nil {
                                Button("手动输入电脑地址", systemImage: "network") {
                                    link.disconnect()
                                    manualAddress = link.saved?.host ?? ""
                                    enteringAddress = true
                                }.frame(minHeight: 44)
                                Button("扫码配对另一台电脑", systemImage: "qrcode.viewfinder", action: scan)
                                    .frame(minHeight: 44)
                            }
                        }
                        if link.saved == nil {
                            Text("手机和电脑需在同一局域网内，或通过 Tailscale 互联。")
                                .font(.footnote).foregroundStyle(Ink.muted)
                        }
                        HStack {
                            Label("后台预览", systemImage: "rectangle.on.rectangle")
                            Spacer()
                            Picker("后台预览", selection: $preview) {
                                ForEach(BackgroundPreview.allCases, id: \.self) { mode in
                                    Text(mode.title).tag(mode)
                                }
                            }.labelsHidden().tint(Ink.amber)
                        }
                    }
                }
                .padding(.horizontal, 24).padding(.vertical, 12)
                .frame(maxWidth: 510)
                .frame(maxWidth: .infinity, alignment: .top)
            }
            .scrollBounceBehavior(.basedOnSize)
        }
    }

    private var attention: some View {
        NavigationStack {
            List {
                let occupied = link.panes.filter { $0.occupiedByOther }
                if !occupied.isEmpty {
                    Section("其他设备正在操作") {
                        ForEach(occupied) { pane in
                            Button {
                                showingAttention = false
                                link.choose(pane)
                            } label: {
                                VStack(alignment: .leading) {
                                    Text(link.paneLabel(pane)).foregroundStyle(.primary)
                                    Text(pane.inputStatus ?? "").font(.caption)
                                }
                            }.disabled(busy)
                        }
                    }
                }
                let pending = link.attentionPanes
                if pending.isEmpty {
                    Text("这台电脑暂无待处理的终端。").foregroundStyle(Ink.muted)
                }
                ForEach(pending) { pane in
                    Button {
                        showingAttention = false
                        link.choose(pane)
                    } label: {
                        VStack(alignment: .leading, spacing: 5) {
                            let signal = link.signal(for: pane)
                            HStack(spacing: 6) {
                                StatusDot(signal: signal).accessibilityHidden(true)
                                Text(link.paneTitle(pane)).foregroundStyle(.primary)
                            }
                            if !link.paneContext(pane).isEmpty { Text(link.paneContext(pane)).foregroundStyle(Ink.muted).font(.caption) }
                            HStack {
                                if let signal { Text(signal.title) }
                                if pane.unread && signal != .output { Text("新输出") }
                            }.foregroundStyle(signal.map { Color(uiColor: $0.color) } ?? Ink.muted).font(.subheadline)
                        }
                    }.disabled(busy)
                }
                if link.computers.count > 1 {
                    Section("其他电脑 · 待操作与失败") {
                        TimelineView(.periodic(from: .now, by: 15)) { tick in
                            Text(link.attentionSummary(at: tick.date)).font(.footnote).foregroundStyle(.secondary)
                        }
                        ForEach(link.attentionComputers, id: \.pin) { record in
                            if let counts = link.summary(for: record) {
                                Button {
                                    showingAttention = false
                                    attentionPin = record.pin
                                } label: {
                                    VStack(alignment: .leading) {
                                        Text(link.computerName(record)).foregroundStyle(.primary)
                                        Text((link.staleSummary(record.pin) ? "已过期 · " : "") +
                                             (counts.waiting + counts.failed > 0 ? counts.label : "暂无待操作或失败"))
                                            .font(.caption)
                                    }
                                }.disabled(busy)
                            } else {
                                Text(link.computerName(record) + " · " + (link.searching ? "查询中" : "暂无统计")).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
            }
            .safeAreaInset(edge: .top) {
                if link.computers.count > 1 {
                    Text("当前 · " + (link.activeName ?? "")).font(.caption).padding(6)
                }
            }
            .task(id: phase) {
                guard phase == .active, link.computers.count > 1 else { return }
                let monitor = link.monitorPeers()
                defer { monitor.cancel() }
                if !link.searching { link.refreshComputers() }
                while !Task.isCancelled {
                    do { try await Task.sleep(for: .seconds(30)) } catch { return }
                    link.pollComputers()
                }
            }.onDisappear { link.stopPolling() }
            .navigationTitle("所有电脑的待处理事项").navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("完成") { showingAttention = false } }
        }.presentationDetents([.medium, .large])
    }

    private func swipe(_ movement: CGSize) {
        guard !busy, !editingDraft, !typing, imageData == nil,
              let next = link.adjacentPane(movement, recent: swipeRecents) else { return }
        link.select(next)
    }

    private var reminders: some View {
        let badge = link.reminderBadge
        return ReminderButton(link: link, badge: badge) {
            typing = false
            showingAttention = true
        }.equatable().frame(width: 42, height: 44)
            .overlay(alignment: .topTrailing) {
                if let signal = badge.signal {
                    Group {
                        if badge.waiting > 0 {
                            Text(badge.waiting > 99 ? "99+" : String(badge.waiting))
                                .font(.system(size: 11, weight: .bold).monospacedDigit())
                                .foregroundStyle(.black).padding(.horizontal, 4)
                                .frame(minWidth: 17, minHeight: 17)
                        } else {
                            Color.clear.frame(width: 11, height: 11)
                        }
                    }
                    .background(Color(uiColor: signal.color), in: Capsule())
                    .overlay(Capsule().stroke(Ink.panel, lineWidth: 1.5))
                    .padding(.top, 3).padding(.trailing, 1)
                    .allowsHitTesting(false).accessibilityHidden(true)
                }
            }.disabled(busy)
    }

    private var accessLabel: String {
        if link.inputSuspended { return "正在确认连接" }
        if link.readOnly { return "本机只读 · 在「…」中关闭" }
        if link.controlPaused { return "电脑已暂停控制" }
        if link.waitingForTerminal { return "已连接电脑" }
        if link.switching { return "正在切换" }
        if !link.control { return "只读" }
        if link.frozen != nil { return "阅读历史画面" }
        if link.inputBlocked { return "暂不可输入" }
        return "可输入"
    }

    private func settingsMenu(_ previous: Pane?, label: String?) -> some View {
        SettingsButton {
            let origin = link.menuContext
            var rows: [UIMenuElement] = []
            @MainActor func action(_ title: String, _ icon: String? = nil, disabled: Bool = false,
                        attributes: UIMenuElement.Attributes = [], checked: Bool = false,
                        available: @escaping () -> Bool = { true }, _ perform: @escaping () -> Void) -> UIAction {
                UIAction(title: title, image: icon.flatMap { UIImage(systemName: $0) },
                         attributes: disabled ? attributes.union(.disabled) : attributes,
                         state: checked ? .on : .off) { _ in
                    guard link.acceptsMenu(origin, allowed: available()) else { return }
                    perform()
                }
            }
            @MainActor func toggle(_ title: String, _ value: Binding<Bool>, requiresIdle: Bool = false) -> UIAction {
                let initial = value.wrappedValue
                return action(title, disabled: requiresIdle && busy, checked: initial,
                              available: { !requiresIdle || !busy }) { value.wrappedValue = !initial }
            }
            let idle = { !busy }
            rows.append(action("连接诊断", "waveform.path.ecg") { showingIncidents = true })
            rows.append(toggle("左右滑动切换最近终端", $swipeRecents))
            rows.append(toggle("显示收藏终端栏", $pinnedBar))
            rows.append(toggle("本机只读", $link.readOnly, requiresIdle: true))
            if let previous, let label {
                rows.append(action("切回 " + label, Self.previousPaneSymbol, disabled: busy, available: idle) {
                    guard link.acceptsPane(previous, from: origin) else { return }
                    typing = false
                    link.choose(previous)
                })
            }
            let canCreate = { !busy && link.frozen == nil && !link.readOnly }
            rows.append(action("新建终端或启动 Codex", "plus.rectangle.on.rectangle",
                               disabled: !canCreate(), available: canCreate) {
                typing = false
                creating = true
            })
            if link.canLocate && link.control {
                rows.append(action("在电脑上定位", "scope", disabled: busy,
                                   available: { !busy && link.canLocate && link.control }, link.locate))
            }
            if link.canReadHistory {
                rows.append(action("回滚历史与跳转", "clock.arrow.circlepath", disabled: busy,
                                   available: { !busy && link.canReadHistory }) {
                    typing = false
                    browsingHistory = true
                    snapshot = ""
                    copying = true
                })
            }
            rows.append(action("全屏阅读", "arrow.up.left.and.arrow.down.right", disabled: busy, available: idle) {
                endEditing()
                immersive = true
            })
            rows.append(action("搜索与选取终端文字", "text.viewfinder") {
                typing = false
                browsingHistory = false
                snapshot = link.frozen ?? link.screen ?? ""
                copying = true
            })
            let commands = { !busy && link.composerContext != nil }
            rows.append(action("快捷命令", "bolt.fill", disabled: !commands(), available: commands) {
                typing = false
                showingCommands = true
            })
            rows.append(action("草稿箱", "tray", disabled: busy, available: idle) {
                typing = false
                showingDrafts = true
            })
            if link.frozen == nil, let input = link.inputAction, !input.take {
                rows.append(action("释放输入权", "keyboard.chevron.compact.down", disabled: busy,
                                   available: { !busy && link.frozen == nil && link.inputAction == input }) {
                    changingInput = input
                })
            }
            if let request = link.recoveryRequest {
                rows.append(action("恢复上次未确认的文字", "arrow.counterclockwise", disabled: busy,
                                   available: { !busy && link.canReplace(request) && link.recoveryRequest?.value == request.value }) { recovering = request })
            }
            if !link.draft.isEmpty {
                let revision = link.draftRevision
                rows.append(action("清除当前草稿", "eraser", disabled: busy, attributes: .destructive,
                                   available: { !busy && link.draftRevision == revision && link.clearRequest != nil }) {
                    confirmingClear = link.clearRequest
                })
            }
            let hands = [("关闭", "none"), ("左手", "left"), ("右手", "right")].map { title, value in
                action(title, checked: hand == value) { hand = value }
            }
            rows.append(UIMenu(title: "单手操作", image: UIImage(systemName: "hand.point.up.left"),
                               options: .singleSelection, children: hands))
            rows.append(action("自定义按键栏", "keyboard") {
                typing = false
                editingKeys = true
            })
            let fonts = UIMenu(options: .displayInline, children: [
                action("缩小字号", "textformat.size.smaller", attributes: .keepsMenuPresented) {
                    textSize = max(10, textSize - 1)
                },
                action("重置字号", "arrow.counterclockwise", attributes: .keepsMenuPresented) { textSize = 14 },
                action("放大字号", "textformat.size.larger", attributes: .keepsMenuPresented) {
                    textSize = min(24, textSize + 1)
                }
            ])
            fonts.preferredElementSize = .medium
            let previews = UIMenu(title: "后台预览", image: UIImage(systemName: "rectangle.on.rectangle"),
                                  options: .singleSelection, children: BackgroundPreview.allCases.map { mode in
                action(mode.title, checked: preview == mode) { preview = mode }
            })
            previews.subtitle = preview.title
            rows.append(UIMenu(title: "终端显示", options: .displayInline,
                               children: [toggle("适应屏幕宽度", $wrap), previews, fonts]))
            if link.computers.contains(where: { $0.pin != link.activePin }) {
                rows.append(action("切换电脑", "desktopcomputer", disabled: busy, available: idle) {
                    typing = false
                    choosingComputer = true
                })
            }
            rows.append(action("断开连接", "power", attributes: .destructive) { leaving = origin })
            return rows
        }.frame(width: 42, height: 44)
    }

    private var header: some View {
        HStack(spacing: 0) {
            Button {
                typing = false
                // The search field can cover the second row in a half-height sheet.
                // Choose once on open so live pane updates never resize the sheet.
                paneHeight = link.panes.count > 1 || !link.sharedWindows.isEmpty || !link.projects.isEmpty || typeSize.isAccessibilitySize ? .large : .medium
                if docked { hideSidebar() } else { showPanes() }
            } label: {
                if sidebarLayout != .compact {
                    Image(systemName: "sidebar.left").frame(width: 44, height: 44)
                        .accessibilityLabel(docked ? "隐藏侧栏" : "显示侧栏")
                }
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 6) {
                        Text(terminalTitle).font(.headline).lineLimit(1).truncationMode(.middle)
                        if sidebarLayout == .compact && (link.panes.count > 1 || !link.sharedWindows.isEmpty || !link.projects.isEmpty) {
                            Image(systemName: "chevron.up.chevron.down").font(.caption2.bold())
                        }
                    }
                    if !landscape && !typeSize.isAccessibilitySize {
                        HStack(spacing: 6) {
                            Circle().fill(link.inputBlocked ? Ink.amber : Ink.live).frame(width: 7, height: 7)
                            let activity = link.panes.first(where: { $0.id == link.target })?.activity
                            ViewThatFits(in: .horizontal) {
                                if link.computers.count > 1, let name = link.activeName {
                                    HStack(spacing: 6) {
                                        Text(name).lineLimit(1).truncationMode(.middle).frame(minWidth: 64)
                                        Text(accessLabel).fixedSize()
                                        if let activity { Text("·  " + activity).fixedSize() }
                                    }
                                }
                                if let activity { Text(accessLabel + " · " + activity) }
                                Text(accessLabel)
                            }.lineLimit(1)
                        }.font(.caption).foregroundStyle(Ink.muted)
                    }
                }
                .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                .contentShape(Rectangle())
            }.allowsHitTesting(!busy)
            .contextMenu {
                if let pane = link.panes.first(where: { $0.id == link.target }) { copyActions(pane) }
            }
            .simultaneousGesture(DragGesture(minimumDistance: 24).onEnded { swipe($0.translation) })
            let previous = link.previousPane
            let previousLabel = previous.map(link.paneLabel)
            if let previous, let previousLabel {
                peekButton(previous, isPaneSwitch: true) {
                    paneSwitchTaps += 1
                    typing = false
                    link.choose(previous)
                } label: {
                    Image(systemName: Self.previousPaneSymbol)
                        .font(.system(size: 20))
                        .symbolRenderingMode(.palette)
                        .foregroundStyle(.white, .white.opacity(0.65))
                        .overlay {
                            // Center the arrows on the front card of the angled stack.
                            Image(systemName: "arrow.triangle.2.circlepath")
                                .font(.system(size: 10, weight: .bold))
                                .foregroundStyle(Ink.panel)
                                .rotationEffect(.degrees(reduceMotion ? 0 : Double(paneSwitchTaps) * 180))
                                .animation(reduceMotion ? nil : .easeOut(duration: 0.22), value: paneSwitchTaps)
                                .offset(x: 3, y: 2)
                                .accessibilityHidden(true)
                        }
                        .frame(width: 44, height: 44)
                }
                .sensoryFeedback(.selection, trigger: paneSwitchTaps)
                .accessibilityLabel("切回 " + previousLabel)
            }
            if let ms = link.latency, !typeSize.isAccessibilitySize {
                Button { showingIncidents = true } label: {
                    VStack(spacing: 1) {
                        if link.saved?.isTailscale == true {
                            Text(link.currentRouteLabel == "Stellar Relay" ? "中继" : link.currentRouteLabel)
                                .font(.caption2).lineLimit(1).minimumScaleFactor(0.7).frame(maxWidth: 68)
                        }
                        Text("\(ms) ms").font(.caption2.monospacedDigit()).fixedSize()
                    }.frame(minWidth: 44, minHeight: 44)
                }.buttonStyle(.plain)
                .foregroundStyle(link.slowResponse ? Ink.amber : Ink.muted)
                .accessibilityLabel("\(link.currentRouteLabel)，往返延迟 \(ms) 毫秒，连接诊断")
            }
            reminders
            settingsMenu(previous, label: previousLabel)
        }
        .foregroundStyle(.white)
        .padding(.leading, 16).padding(.trailing, 5).padding(.vertical, landscape ? 0 : 6)
        .background(Ink.panel)
        .overlay(alignment: .bottom) { Divider() }
    }

    private func shortcut(_ name: String) {
        link.typeKey(name, to: link.target)
    }

    private func shortcutRow(_ shortcuts: [ShortcutKey]) -> some View {
        let origin = link.menuContext
        return HStack(spacing: 2) {
            ForEach(shortcuts) { key in
                Button {
                    UISelectionFeedbackGenerator().selectionChanged()
                    if key == .interrupt { interruptOrigin = link.menuContext }
                    else { shortcut(key.rawValue) }
                } label: {
                    Group {
                        if let symbol = key.symbol { Image(systemName: symbol) }
                        else { Text(key.title) }
                    }.frame(minWidth: key == .backtab ? 80 : key == .interrupt ? 60 : 28)
                }
                .accessibilityLabel(key.title)
                .accessibilityHint(key.gestureHint)
                .overlay {
                    if [.left, .right, .up, .down, .backspace].contains(key), phase == .active, !composing {
                        CursorKeyTouch(key: key, origin: origin) { step, automatic in
                            link.cursorKey(step, origin: origin, automatic: automatic)
                        }.accessibilityHidden(true)
                    }
                }
            }
        }
    }

    private func openDraft(from origin: Link.MenuContext) {
        guard link.acceptsMenu(origin, allowed: !busy && link.composerContext != nil) else { return }
        typing = false
        editingDraft = true
        draftFocused = true
    }

    private func conversationAction(_ origin: Link.MenuContext, active: Bool) -> some View {
        let program = link.inputProgram
        return Button(active ? "切回实时输入" : "对话输入", systemImage: active ? "terminal" : "text.bubble") {
            guard !busy, link.inputProgram == program, link.setConversationInput(!active, from: origin) else { return }
            if !active { openDraft(from: origin) }
        }.disabled(busy || link.composerContext == nil)
    }

    private var keys: some View {
        HStack(spacing: 2) {
            let origin = link.menuContext
            let conversation = link.conversationInput
            StableMenu(state: InputMenuState(program: link.inputProgram, origin: origin,
                busy: busy, landscape: landscape, replies: landscape ? landscapeReplies : showReplies,
                commands: link.composerContext != nil,
                photos: link.acceptsPhotos && link.retryPhoto == nil, pasted: !link.pastedPhotos.isEmpty,
                conversation: conversation)) {
                Menu {
                    conversationAction(origin, active: conversation)
                    Button("快捷命令", systemImage: "bolt.fill") {
                        guard link.acceptsMenu(origin, allowed: !busy && link.composerContext != nil) else { return }
                        typing = false
                        showingCommands = true
                    }.disabled(busy || link.composerContext == nil)
                    Toggle(landscape ? "横屏显示快捷回复栏" : "显示快捷回复栏", isOn: landscape ? $landscapeReplies : $showReplies)
                    Button("编辑多行文字", systemImage: "square.and.pencil") {
                        openDraft(from: origin)
                    }
                    Button("语音听写", systemImage: "mic") {
                        guard link.acceptsMenu(origin, allowed: !busy && link.composerContext != nil) else { return }
                        dictate()
                    }
                    if !link.pastedPhotos.isEmpty {
                        Button("最近粘贴的图片", systemImage: "photo.stack") {
                            guard link.acceptsMenu(origin) else { return }
                            showPastedPhotos()
                        }
                    }
                    Button("拍照", systemImage: "camera") {
                        openPhotoStudio(camera: true, from: origin)
                    }.disabled(!link.acceptsPhotos || link.retryPhoto != nil)
                    Button("选择照片或截图", systemImage: "photo") {
                        openPhotoStudio(camera: false, from: origin)
                    }.disabled(!link.acceptsPhotos || link.retryPhoto != nil)
                    Divider()
                    Button("Shift + Tab") {
                        if link.acceptsMenu(origin, allowed: link.canUseMenuKey) { link.typeKey("backtab", to: origin.target) }
                    }
                    Button("Ctrl+C · 中断任务", role: .destructive) {
                        if link.acceptsMenu(origin, allowed: link.canUseMenuKey) { interruptOrigin = origin }
                    }
                } label: {
                    Image(systemName: "plus.circle").font(.title3).frame(width: 32, height: landscape ? 36 : 42)
                }.buttonStyle(.plain).accessibilityLabel("更多输入方式").allowsHitTesting(!busy)
            }.equatable()
            Button {
                typing = false
                showingCommands = true
            } label: {
                Image(systemName: "bolt.fill").foregroundStyle(Ink.amber)
            }
            .frame(width: 34)
            .accessibilityLabel("快捷命令")
            .accessibilityIdentifier("terminal.presets")
            .disabled(busy || link.composerContext == nil)
            let shortcuts = ShortcutKey.decode(shortcutLayout)
            ViewThatFits(in: .horizontal) {
                shortcutRow(shortcuts)
                ScrollView(.horizontal, showsIndicators: false) {
                    shortcutRow(shortcuts).scrollTargetLayout()
                }.scrollTargetBehavior(.viewAligned)
            }
            Button {
                UISelectionFeedbackGenerator().selectionChanged()
                if !typing && conversation { openDraft(from: origin) }
                else { typing.toggle() }
            } label: {
                Image(systemName: typing ? "keyboard.chevron.compact.down" : (conversation ? "text.bubble" : "keyboard"))
                    .foregroundStyle(Ink.amber)
            }
            .frame(width: landscape ? 48 : 38)
            .accessibilityLabel(typing ? "收起键盘" : (conversation ? "打开对话输入" : "打开键盘"))
            .contextMenu {
                conversationAction(origin, active: conversation)
                Button("编辑多行文字", systemImage: "square.and.pencil") {
                    openDraft(from: origin)
                }.disabled(busy || link.composerContext == nil)
            }
        }
        .buttonStyle(Keycap(compact: landscape && !typeSize.isAccessibilitySize))
        .disabled((link.sending && !link.streaming) || link.switching || link.target.isEmpty)
        .allowsHitTesting(!composing)
        .font(.system(.subheadline, design: .monospaced, weight: .medium))
        .foregroundStyle(Color.white.opacity(0.92))
        .frame(minHeight: landscape ? 36 : 42)
    }

    private struct Keycap: ButtonStyle {
        let compact: Bool
        func makeBody(configuration: Configuration) -> some View {
            configuration.label
                .lineLimit(1).minimumScaleFactor(0.7)
                .frame(maxWidth: .infinity, minHeight: compact ? 34 : 36)
                .background(configuration.isPressed ? Ink.amber.opacity(0.45) : Ink.raised,
                            in: RoundedRectangle(cornerRadius: 8))
                .frame(minHeight: compact ? 40 : 44).contentShape(Rectangle())
        }
    }

    private func endEditing() {
        typing = false
        composing = false
        editingDraft = false
        draftFocused = false
    }

    private func openPhotoStudio(camera: Bool, from origin: Link.MenuContext) {
        guard link.acceptsMenu(origin, allowed: !busy && link.acceptsPhotos && link.retryPhoto == nil),
              let context = link.composerContext, link.acceptsSelection(context) else { return }
        typing = false
        link.sentImage = false
        link.error = ""
        photoStudio = PhotoStudio.Request(origin: context, camera: camera, destination: link.destinationLabel)
    }

    private func clearInputTools() {
        voice.stop()
        clearAttachments()
    }

    // A delayed photo receipt must not stop a newer dictation session.
    private func clearAttachments() {
        previews = []
        imageTarget = ""
        imageKey = nil
    }

    private func dictate() {
        guard var session = link.beginDictation() else { return }
        editingDraft = true
        typing = false
        link.error = ""
        voice.start(update: { words in
            if !link.applyDictation(words, session: &session) { voice.stop() }
        }, failure: { link.error = $0 })
    }

    private func showPastedPhotos(choose: Bool = false, id: UUID? = nil) {
        let items = id == nil ? link.pastedPhotos : link.inlinePhotos
        guard !items.isEmpty, !composing, !voice.active else { return }
        let index = items.firstIndex { $0.id == id }
        guard id == nil || index != nil else { return }
        typing = false
        gallery = PhotoGallery(title: id == nil ? "本机最近粘贴" : "当前输入图片",
                               images: items.map(\.data), start: choose ? index : items.count - 1)
    }

    private func previewButton(_ index: Int, width: CGFloat, height: CGFloat) -> some View {
        Button {
            guard previews.indices.contains(index) else { return }
            gallery = PhotoGallery(title: "待发送图片", images: previews, start: index)
        } label: {
            PhotoThumbnail(data: previews[index]).frame(width: width, height: height)
        }.buttonStyle(.plain).accessibilityLabel("预览待发送图片 \(index + 1)")
    }

    private var attachment: some View {
        HStack {
            if imageData != nil {
                if previews.count == 1 { previewButton(0, width: 68, height: 52) }
                Text("\(previews.count) 张图片 → " + link.destinationLabel).font(.caption).lineLimit(2)
                Spacer()
                Button("移除") { link.discardPhoto(); clearAttachments() }
                Button("确认重发") { if let imageKey { link.sendPhotos(previews, to: imageTarget, key: imageKey) } }
                    .buttonStyle(.bordered).disabled(imageKey == nil || imageKey != link.composerDestination || !link.acceptsPhotos || link.inputBlocked || link.frozen != nil)
            }
        }.disabled(link.sending)
    }

    private var composer: some View {
        VStack(spacing: 8) {
            Label(link.destinationLabel, systemImage: "arrow.up.right.square")
                .font(.caption).foregroundStyle(highlightTarget ? Ink.amber : Ink.muted).lineLimit(2).truncationMode(.middle)
                .frame(maxWidth: .infinity, alignment: .leading)
            TextField(link.conversationInput ? "写消息，点发送后提交" : "编辑文字", text: $link.draft, axis: .vertical)
                .lineLimit(1...(landscape ? 3 : 6)).disabled(voice.active || link.sending)
                .focused($draftFocused).autocorrectionDisabled(!link.conversationInput && !draftCorrection).textInputAutocapitalization(.never)
                .font(.body).lineSpacing(3)
                .padding(.horizontal, 12).padding(.vertical, 10)
                .frame(minHeight: 44)
                .accessibilityIdentifier("draft.inline")
                .background(Ink.canvas, in: RoundedRectangle(cornerRadius: 10))
            let actions = typeSize.isAccessibilitySize && !landscape ? AnyLayout(VStackLayout()) : AnyLayout(HStackLayout())
            actions {
                Button("收起") { voice.stop(); editingDraft = false }
                if !voice.active {
                    Button("全屏编辑", systemImage: "arrow.up.left.and.arrow.down.right") {
                        draftFocused = false
                        fullEditor = link.composerDestination
                    }.labelStyle(.iconOnly).frame(minWidth: 44, minHeight: 44).contentShape(Rectangle())
                }
                if !typeSize.isAccessibilitySize || landscape { Spacer() }
                if voice.active {
                    Button("停止听写") { voice.stop() }.foregroundStyle(.red)
                } else {
                    Button("只输入") { link.submit(execute: false) }.disabled(link.draft.isEmpty || link.inputBlocked || link.frozen != nil)
                    let destination = link.composerDestination
                    let content = link.draft
                    let revision = link.draftRevision
                    let retry = link.canRetryReturn
                    Button(retry ? "仅补回车" : "发送") { link.submit() }
                        .buttonStyle(.borderedProminent)
                        .contextMenu {
                            Button("只输入") { link.submitMenu(content, to: destination, revision: revision, execute: false, retry: retry) }
                            Button(retry ? "仅补回车" : "输入并回车") {
                                link.submitMenu(content, to: destination, revision: revision, execute: true, retry: retry)
                            }
                        }
                        .disabled(content.isEmpty || link.inputBlocked || link.frozen != nil)
                }
            }.disabled(link.sending)
        }
        .onChange(of: link.sending) { wasSending, sending in
            if wasSending && !sending && link.draft.isEmpty { editingDraft = false }
        }
    }

    private var readOnlyHint: String {
        if link.readOnly { return "本机只读" }
        if link.controlPaused { return "控制已暂停，请在电脑端检查暂停或锁屏设置" }
        if link.temporaryReadOnly { return "临时只读，可在电脑端「共享状态总览」恢复" }
        return "当前只读，请在电脑端「共享与权限」允许输入"
    }

    private func terminal(_ screen: String) -> some View {
        VStack(spacing: 0) {
            ConsoleLayer { header }
            if pinnedBar && !landscape && link.panes.contains(where: link.pinned) {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack {
                        ForEach(link.matchingPanes("").filter(link.pinned)) { pane in
                            peekButton(pane) { typing = false; link.choose(pane) } label: {
                                HStack(spacing: 5) {
                                    StatusDot(signal: link.signal(for: pane))
                                    Label(link.paneLabel(pane), systemImage: pane.id == link.target ? "checkmark" : "star")
                                        .lineLimit(1)
                                }.frame(maxWidth: 240)
                            }.buttonStyle(.bordered).disabled(busy || pane.id == link.target)
                        }
                    }.font(.caption).padding(.horizontal, 12)
                }
            }
            if let end = link.shareEndsAt {
                TimelineView(.periodic(from: .now, by: 1)) { tick in
                    let seconds = max(0, Int(ceil(end.timeIntervalSince(tick.date))))
                    if !landscape || seconds <= 300 {
                        Label((seconds <= 300 ? "共享即将结束 · " : "共享剩余 ") + String(format: "%d:%02d", seconds / 60, seconds % 60),
                              systemImage: seconds <= 300 ? "exclamationmark.triangle" : "timer")
                            .font(.caption.monospacedDigit()).foregroundStyle(seconds <= 300 ? Ink.amber : Ink.muted)
                            .padding(.vertical, 4)
                    }
                }
            }
            if link.frozen == nil && link.inputState != .idle {
                HStack {
                    switch link.inputState {
                    case .mine:
                        Label("本机输入中", systemImage: "keyboard")
                    case .busy:
                        if link.resumeIn > 0 {
                            Text(link.inputOwner + " 正在操作 · 约\(link.resumeIn)秒后恢复")
                        } else {
                            Text(link.inputOwner + (link.takeIn > 0 ? " 输入中 · 约\(link.takeIn)秒后可接管" : " 输入中，请稍候"))
                                .lineLimit(2)
                        }
                    case .available: Text(link.inputOwner + " 有未完成输入").lineLimit(2)
                    case .released: Text("已保留输入行，可直接输入")
                    case .idle: EmptyView()
                    }
                    if let action = link.inputAction, !action.take {
                        Button("释放输入权") { changingInput = action }
                            .fixedSize().buttonStyle(.bordered).disabled(busy || !link.control)
                    }
                }.font(.footnote).foregroundStyle(link.inputBlocked ? Ink.amber : Ink.muted).padding(6)
            }
            if link.slowResponse {
                Label("网络响应较慢，请等待确认，避免重复发送", systemImage: "wifi.exclamationmark")
                    .font(.caption).foregroundStyle(Ink.amber).padding(.vertical, 5)
            }
            if link.waitingForTerminal {
                Spacer()
                if link.missingSession {
                    Text("上次的终端已结束或不再共享，请重新选择。").foregroundStyle(Ink.amber).padding()
                }
                if !link.panes.isEmpty || !link.sharedWindows.isEmpty {
                    Button("选择共享终端", systemImage: "rectangle.split.2x1") {
                        showPanes()
                    }.disabled(busy)
                } else if link.readOnly { Text("本机只读，等待电脑启动终端") } else if link.projects.isEmpty {
                    Text("请在电脑上启动当前终端，或允许从手机新建终端并选择项目目录。")
                        .multilineTextAlignment(.center).foregroundStyle(Ink.muted).padding(24)
                } else {
                    Button("新建终端或启动 Codex", systemImage: "plus.rectangle.on.rectangle") {
                        creating = true
                    }.disabled(busy)
                }
                Spacer()
            } else {
                terminalContent(screen)
            }
        }
    }

    @ViewBuilder
    private func terminalContent(_ screen: String) -> some View {
        reader(screen)
        ConsoleLayer { feedbackAndInput.disabled(link.inputSuspended) }
    }

    private func reader(_ screen: String) -> some View {
        let destination = link.target
        let origin = link.menuContext
        return TerminalReader(screen: screen, colors: link.visibleColors, cursor: link.cursor,
                       enabled: !immersive && link.control && !link.inputBlocked && !link.switching && !editingDraft && imageData == nil,
                       typing: $typing, composing: $composing,
                       sendText: { link.type($0, to: destination) },
                       sendKey: { link.typeKey($0, to: destination) }, size: Binding(get: { textSize }, set: { textSize = $0 }), wrap: wrap, swipe: { if !immersive { swipe($0) } }, frozen: $link.frozen,
                       restoredAnchor: link.readingAnchor,
                       inspect: { content, row in
                           guard !busy, link.target == destination else { return }
                           endEditing()
                           snapshot = content
                           pressedRow = row
                           linesVisible = true
                       },
                       remember: { link.scrolled(to: $0, target: destination) },
                       historyLink: link, historyBlocked: busy || copying || linesVisible || editingDraft,
                       openPhotos: link.pastedPhotos.isEmpty ? nil : { showPastedPhotos(choose: true, id: $0) },
                       openConversation: link.conversationInput ? { openDraft(from: origin) } : nil)
            .id(link.target)
    }

    @ViewBuilder private var menuWarning: some View {
        if !link.menuWarning.isEmpty {
            Text(link.menuWarning).font(.footnote).foregroundStyle(Ink.amber).padding(6)
        }
    }

    @ViewBuilder private var feedbackAndInput: some View {
        if !choosingPane { menuWarning }
        if !link.error.isEmpty {
            Text(link.error).font(.footnote).foregroundStyle(.red).padding(8)
        } else if !link.delivery.isEmpty {
            Text(link.delivery).font(.footnote).foregroundStyle(Ink.live).padding(6)
        } else if link.sentImage {
            Label("图片已粘贴，请核对终端后再回车", systemImage: "checkmark.circle")
                .font(.footnote).foregroundStyle(Ink.live).padding(8)
        }
        VStack(spacing: 4) {
            if link.hasInputPermission {
                if let notice = link.uncertainNotice {
                    Text(notice).font(.footnote).foregroundStyle(Ink.amber)
                }
                if let info = link.restoredDraftInfo, !link.draft.isEmpty {
                    Text(info).font(.caption).foregroundStyle(highlightTarget ? Ink.amber : Ink.muted).lineLimit(2).truncationMode(.middle)
                }
                if highlightTarget && !editingDraft && !link.waitingForTerminal && link.restoredDraftInfo == nil {
                    Label(link.destinationLabel, systemImage: "arrow.up.right.square")
                        .font(.caption.bold()).foregroundStyle(Ink.amber).lineLimit(2).truncationMode(.middle)
                }
                if link.canRecoverPaste {
                    HStack {
                        Text(link.draft.isEmpty ? "暂存文字未发送" : "先处理草稿再取回暂存文字")
                        Button("取回") {
                            link.recoverPaste()
                            typing = false
                            editingDraft = true
                            draftFocused = true
                        }.disabled(!link.draft.isEmpty || busy)
                        Button("丢弃", role: .destructive) { link.discardPaste() }
                    }.font(.footnote)
                }
                if let pin = link.composerDestination?.computer, link.canUndoRemoval(on: pin) {
                    Button("撤销移除暂存") { link.undoRemoval(on: pin) }.font(.footnote)
                }
                if link.uploadingPhotos {
                    if link.canPausePhotos {
                        if link.pauseAfterPhoto {
                            Text("等待当前图片确认…").font(.footnote)
                        } else {
                            HStack {
                                Button("暂停后续图片") { link.pausePhotos() }
                                Button("取消剩余", role: .destructive) { link.pausePhotos(cancelRemaining: true) }
                            }.font(.footnote)
                        }
                    }
                } else if let retry = link.retryPhoto {
                    HStack {
                        Text("图片未确认，请先核对终端").foregroundStyle(Ink.amber)
                        if imageData == nil {
                            Button("查看并重试") {
                                typing = false
                                imageTarget = link.target
                                imageKey = link.composerDestination
                                previews = link.currentBatch?.remaining ?? [retry]
                            }
                            Button("取消剩余") { link.discardPhoto() }
                        } else if previews.count > 1 {
                            Button("仅重试首张") {
                                if let imageKey { link.sendPhotos(previews, to: imageTarget, key: imageKey, oneOnly: true) }
                            }.disabled(busy || !link.acceptsPhotos || link.inputBlocked || link.frozen != nil)
                        }
                    }.font(.footnote)
                }
                if !link.uploadingPhotos && imageData != nil {
                    if previews.count > 1 {
                        ScrollView(.horizontal) {
                            HStack {
                                ForEach(previews.indices, id: \.self) { index in
                                    previewButton(index, width: 54, height: 44)
                                        .overlay(alignment: .bottomTrailing) {
                                            Text(String(index + 1)).font(.caption2).background(.black).allowsHitTesting(false)
                                        }
                                }
                            }
                        }
                    }
                    attachment
                }
                if editingDraft { composer }
                else if imageData == nil {
                    if !link.draft.isEmpty {
                        Button("继续编辑草稿", systemImage: "square.and.pencil") {
                            typing = false
                            editingDraft = true
                            draftFocused = true
                        }.font(.footnote).disabled(busy)
                    }
                    if (landscape ? landscapeReplies : showReplies) && !typing {
                        ReplyBar(link: link) { editingDraft = true; draftFocused = true }.disabled(busy)
                    }
                    keys.disabled(link.inputBlocked || link.frozen != nil)
                        .frame(maxWidth: hand == "none" ? (isPad ? 620 : .infinity) : 286)
                        .frame(maxWidth: .infinity, alignment: hand == "none" && isPad ? .center : (hand == "left" ? .leading : .trailing))
                }
            } else {
                Label(readOnlyHint, systemImage: "lock")
                    .font(.footnote).foregroundStyle(Ink.muted).padding(.vertical, 10)
            }
        }
        .padding(.horizontal, 12).padding(.top, landscape ? 1 : 5).padding(.bottom, landscape ? 1 : 7)
        .frame(maxWidth: .infinity).background(Ink.panel.ignoresSafeArea(edges: .bottom))
        .overlay(alignment: .top) { Divider() }
    }

    private var presentedConsole: some View {
        ZStack {
            Ink.canvas.ignoresSafeArea()
            if let screen = link.screen, immersive {
                reader(screen).overlay(alignment: .topTrailing) {
                    Button("退出全屏", systemImage: "arrow.down.right.and.arrow.up.left") { immersive = false }
                        .labelStyle(.iconOnly).buttonStyle(.borderedProminent).padding(8)
                }
            } else if let screen = link.screen {
                HStack(spacing: 0) {
                    if docked {
                        ConsoleLayer { sharedItems }.frame(width: 260)
                        Divider()
                    }
                    ConsoleLayer { terminal(screen) }
                        .frame(maxWidth: .infinity)
                        // System overlays can end editing before the keyboard inset clears.
                        .ignoresSafeArea(.keyboard, edges: typing || draftFocused ? [] : .bottom)
                }
                // Keep the list above the search keyboard without shrinking the terminal reader.
                .overlay { if !choosingPane { PeekCard(link: link) } }
            } else if let preview = link.reconnectPreview {
                VStack(alignment: .leading, spacing: 12) {
                    HStack {
                        ProgressView()
                        Text("正在恢复连接 · 上次画面，只读").font(.footnote)
                        Spacer()
                        Button("取消") { link.disconnect() }
                    }
                    Text(preview).font(.system(.caption, design: .monospaced))
                        .foregroundStyle(Ink.muted).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottomLeading)
                        .truncationMode(.head).clipped().allowsHitTesting(false)
                }.padding()
            } else {
                ConsoleLayer { connectionPage }
            }
        }
        .safeAreaInset(edge: .top) {
            if link.canUndoClear {
                HStack {
                    Text("已清除当前草稿")
                    Button("撤销") { link.undoClear() }
                }.font(.footnote).foregroundStyle(Ink.amber).padding(8)
            }
            if !link.connected, !link.autoRetry, let record = link.saved,
               let failures = link.cleanupFailures[record.pin] {
                HStack {
                    Text(link.computerName(record) + (failures.isEmpty
                        ? " · 无法读取草稿目录，已保留草稿"
                        : " · 有 \(failures.count) 条草稿未能清除"))
                    Button("重试清理") { link.confirmClear(record, retry: true) }.fixedSize()
                }.font(.footnote).foregroundStyle(Ink.amber).padding(8)
            }
            if !link.pendingCleanup.isEmpty {
                HStack {
                    Text("已移除配对，部分本机数据尚未清除")
                    Button("重试清理") { link.retryCleanup() }
                }.font(.footnote).foregroundStyle(Ink.amber).padding(8)
            }
            if link.unsavedCount > 0 {
                HStack {
                    Text("\(link.unsavedCount) 条草稿更改尚未保存，正在重试。退出前请复制重要内容。")
                    Button("立即重试") { link.retryDrafts() }.fixedSize()
                }.font(.footnote).foregroundStyle(Ink.amber).padding(8)
            }
            if !link.draftWarning.isEmpty {
                Text(link.draftWarning).font(.footnote).foregroundStyle(Ink.amber)
            }
        }
        .preferredColorScheme(.dark)
        .tint(Ink.amber)
        .onAppear { link.startOnce() }
        .sheet(isPresented: $showingAttention, onDismiss: {
            if let pin = attentionPin, pin != link.activePin { openAttention(pin) }
        }) { attention }
        .sheet(isPresented: $choosingComputer, onDismiss: {
            if let pin = attentionPin { openAttention(pin) }
            else if link.projectFilter != nil { showPanes() }
        }) { computerPicker }
        .sheet(isPresented: $showingIncidents) { incidentLog }
        .sheet(isPresented: $choosingPane, onDismiss: {
            if !docked { paneQuery = ""; filter = .all; link.clearProjectFilter() }
        }) { sharedItems.presentationDetents([.medium, .large], selection: $paneHeight) }
        .sheet(isPresented: $showingCommands) {
            CommandBox(link: link) { editingDraft = true; draftFocused = true }
        }
        .sheet(isPresented: $showingDrafts) {
            DraftBox(link: link) { editingDraft = true; draftFocused = true }
        }
        .fullScreenCover(isPresented: Binding(get: { fullEditor != nil }, set: { if !$0 { fullEditor = nil } }), onDismiss: {
            if editingDraft && link.composerContext != nil { draftFocused = true }
        }) {
            if let key = fullEditor { DraftEditor(link: link, key: key) }
        }
        .sheet(isPresented: $editingKeys) { ShortcutEditor(layout: $shortcutLayout) }
        .alert("释放输入权？", isPresented: Binding(
            get: { changingInput != nil }, set: { if !$0 { changingInput = nil } }),
            presenting: changingInput) { action in
            Button("取消", role: .cancel) {}
            Button("确认释放") { link.changeInput(action) }
        } message: { _ in
            Text(link.destinationLabel + "\n当前输入行会保留。请先核对已有文字，避免拼接或执行未完成的命令。")
        }
        .alert(link.resendRequest?.uncertain == false ? "发送前确认" : (link.resendRequest?.returnTicket == nil ? "上次发送可能已生效" : "仅补发回车？"), isPresented: Binding(
            get: { link.resendRequest != nil }, set: { if !$0 { link.resendRequest = nil } }),
            presenting: link.resendRequest) { request in
            Button("取消", role: .cancel) {}
            Button(request.returnTicket != nil ? "仅补发回车" : (request.execute ? "确认发送并回车" : "确认只输入"), role: request.uncertain ? .destructive : nil) {
                link.confirmResend(request)
            }
        } message: { request in
            Text(link.destinationLabel + "\n" + request.preview + (!request.uncertain ? "" : request.returnTicket != nil
                ? "\n文字已输入。请核对当前输入行，确认后只发送一次回车。"
                : "\n请先核对终端。重复发送可能导致命令执行两次。"))
        }
        .alert("手动连接已配对的电脑", isPresented: $enteringAddress) {
            TextField("IPv4 或 IPv6 地址", text: $manualAddress)
                .keyboardType(.asciiCapable).textInputAutocapitalization(.never).autocorrectionDisabled()
            Button("连接") { link.connectManually(manualAddress) }
            Button("取消", role: .cancel) {}
        } message: { Text("请输入 " + (link.saved.map(link.computerName) ?? "电脑") + " 的新地址。") }
        .confirmationDialog("断开后电脑上的任务仍会继续运行", isPresented: Binding(
            get: { leaving != nil }, set: { if !$0 { leaving = nil } }),
            titleVisibility: .visible, presenting: leaving) { origin in
            Button("断开连接", role: .destructive) {
                if link.acceptsMenu(origin) { link.disconnect() }
            }
        }
        .confirmationDialog("恢复上次未确认的文字？", isPresented: Binding(get: { recovering != nil }, set: { if !$0 { recovering = nil } }), titleVisibility: .visible, presenting: recovering) { request in
            Button("替换当前草稿") {
                if link.restoreSubmission(request) {
                    typing = false
                    editingDraft = true
                    draftFocused = true
                }
            }
            Button("取消", role: .cancel) {}
        } message: { _ in Text("文字可能已输入电脑，请先核对终端。恢复只填入编辑框。") }
        .confirmationDialog("清除当前草稿？", isPresented: Binding(
            get: { confirmingClear != nil }, set: { if !$0 { confirmingClear = nil } }),
            titleVisibility: .visible, presenting: confirmingClear) { request in
            Button("清除草稿", role: .destructive) { link.confirmDiscard(request) }
            Button("取消", role: .cancel) {}
        } message: { _ in Text("仅清除当前终端的草稿，可在 8 秒内撤销。") }
        .confirmationDialog("清除这台电脑的全部草稿？", isPresented: Binding(
            get: { clearingDrafts != nil }, set: { if !$0 { clearingDrafts = nil } }),
            titleVisibility: .visible, presenting: clearingDrafts) { record in
            Button("清除草稿", role: .destructive) { link.confirmClear(record) }
            Button("取消", role: .cancel) {}
        } message: { record in
            Text(link.computerName(record) + " · " + record.address + "\n包括尚未保存的草稿。此操作无法撤销。")
        }
        .confirmationDialog("移除这台电脑的配对？", isPresented: Binding(
            get: { forgetting != nil }, set: { if !$0 { forgetting = nil } }),
            titleVisibility: .visible, presenting: forgetting) { record in
            Button("移除本机配对", role: .destructive) { link.forget(record) }
            Button("取消", role: .cancel) {}
        } message: { record in
            Text(link.computerName(record) + " · " + record.address + "\n同时删除该电脑的本机草稿和常用命令。如需撤销授权，请在电脑上移除设备。")
        }
        .statusBarHidden(immersive)
        .sheet(isPresented: $linesVisible, onDismiss: { snapshot = ""; pressedRow = nil }) { OutputLines(snapshot, focus: pressedRow) }
        .sheet(isPresented: $copying, onDismiss: { snapshot = ""; link.resetHistory() }) {
            ScreenSearch(snapshot: snapshot, link: link, historyMode: browsingHistory, size: textSize).equatable()
        }
        .sheet(isPresented: $creating) {
            NavigationStack {
                projectChooser.toolbar { Button("取消") { creating = false } }
            }.tint(Ink.amber).presentationDetents([.medium, .large])
        }
        .sheet(isPresented: $scanning) {
            Scanner { value in
                scanning = false
                link.connect(value)
            }.ignoresSafeArea()
        }
        .confirmationDialog("中断当前任务？", isPresented: Binding(
            get: { interruptOrigin != nil }, set: { if !$0 { interruptOrigin = nil } }),
            titleVisibility: .visible, presenting: interruptOrigin) { origin in
            Button("发送 Ctrl+C", role: .destructive) {
                if link.acceptsMenu(origin, allowed: link.canUseMenuKey) { link.key("interrupt") }
            }
        } message: { _ in
            Text(link.destinationLabel)
        }
    }

    private var consoleWithPhotos: some View {
        presentedConsole
        .fullScreenCover(item: $gallery) { PhotoViewer($0) }
        .fullScreenCover(item: $photoStudio) { request in
            PhotoStudio(request: request, link: link)
        }
        .onChange(of: link.sending) { wasSending, sending in
            if wasSending && !sending && imageData != nil, let batch = link.currentBatch { previews = batch.remaining }
        }
        .onChange(of: link.currentBatch?.id) { previous, current in
            if previous != nil && current == nil { clearAttachments() }
        }
        .onChange(of: link.sentImage) { _, sent in if sent { clearAttachments() } }
    }

    private var activeDestination: String {
        guard link.screen != nil else { return "" }
        return (link.activePin ?? "") + link.target
    }

    var body: some View {
        consoleWithPhotos
        .background {
            if isPad {
                Color.clear.onGeometryChange(for: SidebarLayout.self) { SidebarLayout($0.size) } action: { layout in
                    sidebarLayout = layout
                    if docked { choosingPane = false }
                }.ignoresSafeArea(.keyboard)
            }
        }
        .task(id: activeDestination) {
            guard link.composerDestination != nil else { highlightTarget = false; return }
            highlightTarget = true
            do { try await Task.sleep(for: .seconds(3)) } catch { return }
            highlightTarget = false
        }
        .onChange(of: link.inputProgram) { _, _ in
            // Leave the draft intact, but require a new tap before typing into another program.
            if typing || editingDraft { endEditing() }
        }
        .onChange(of: link.menuContext) { _, _ in
            gallery = nil
            immersive = false
            linesVisible = false
            copying = false
            snapshot = ""
            interruptOrigin = nil
            link.sentImage = false
            endEditing()
            clearInputTools()
        }
        .onChange(of: link.inputAction) { _, new in
            if let changingInput, changingInput != new { self.changingInput = nil }
        }
        .onChange(of: link.canReadHistory) { _, allowed in
            if !allowed && linesVisible {
                linesVisible = false
                pressedRow = nil
                snapshot = ""
            }
        }
        .onChange(of: link.frozen != nil) { _, reading in
            if reading {
                typing = false
                changingInput = nil
                interruptOrigin = nil
            }
        }
        .onChange(of: link.control) { _, enabled in
            if !enabled { changingInput = nil; interruptOrigin = nil; endEditing(); clearInputTools() }
        }
        .onChange(of: link.projectFilter) { _, item in
            if item != nil && !choosingComputer && link.screen != nil { showPanes() }
        }
        .onChange(of: link.waitingForTerminal && !link.panes.isEmpty) { _, needsSelection in
            if needsSelection && attentionPin == nil && !showingAttention { showPanes() }
        }
        .onChange(of: link.activePin) { _, pin in
            if pin != attentionPin && !choosingComputer { attentionPin = nil }
        }
        .onChange(of: link.screen == nil) { _, disconnected in
            if disconnected {
                immersive = false; linesVisible = false; showingAttention = false; link.frozen = nil; copying = false; snapshot = ""; creating = false; leaving = nil; typing = false
                choosingPane = false; choosingComputer = false
            } else if let pin = attentionPin, pin == link.activePin {
                lastOverview = pin
                attentionPin = nil
                showingAttention = true
            } else if let pin = link.activePin, lastOverview != pin {
                attentionPin = nil
                lastOverview = pin
                if link.projectFilter != nil || (!isPad && !link.restoredPane && (link.panes.count > 1 || !link.sharedWindows.isEmpty || !link.projects.isEmpty || link.computers.count > 1)) {
                    showPanes()
                }
            }
        }
        .privacySensitive()
        .onReceive(NotificationCenter.default.publisher(for: UIScene.willDeactivateNotification)) { note in
            if let scene = note.object as? UIWindowScene { PreviewShield.update(scene, mode: preview) }
        }
        .onReceive(NotificationCenter.default.publisher(for: UIScene.didActivateNotification)) { note in
            if let scene = note.object as? UIWindowScene { PreviewShield.update(scene, mode: .normal) }
        }
        .onChange(of: phase) { _, new in
            if new != .active { link.endPeek() }
            if new == .inactive { link.flushDraft() }
            if new == .background {
                voice.stop()
                link.background()
            }
            if new == .active { link.foreground() }
        }
    }
}

private struct RouteHistory: View {
    let samples: [Int]
    var body: some View {
        let peak = max(100, samples.max() ?? 0)
        return VStack(alignment: .leading, spacing: 4) {
            Text("\(peak) ms").font(.caption2.monospacedDigit()).foregroundStyle(.secondary)
            Canvas { context, size in
                let step = size.width / CGFloat(max(1, samples.count))
                var curve = Path()
                var gap = true
                for (index, value) in samples.enumerated() {
                    let x = (CGFloat(index) + 0.5) * step
                    let y = value < 0 ? 4 : 4 + (size.height - 8) * (1 - CGFloat(value) / CGFloat(peak))
                    let point = CGPoint(x: x, y: y)
                    if value < 0 {
                        context.fill(Path(CGRect(x: x - 3, y: y - 3, width: 6, height: 6)), with: .color(.orange))
                        gap = true
                    } else {
                        if gap { curve.move(to: point) } else { curve.addLine(to: point) }
                        gap = false
                        context.fill(Path(ellipseIn: CGRect(x: x - 2, y: y - 2, width: 4, height: 4)), with: .color(.teal))
                    }
                }
                context.stroke(curve, with: .color(.teal), lineWidth: 2)
            }.frame(height: 70)
            HStack {
                Text("0 ms")
                Spacer()
                if samples.contains(-1) { Text("橙色方块表示超时") }
                Text("现在")
            }.font(.caption2).foregroundStyle(.secondary)
        }.accessibilityElement(children: .ignore)
        .accessibilityLabel("最近心跳，毫秒")
        .accessibilityValue(samples.map { $0 < 0 ? "超时" : String($0) }.joined(separator: "，"))
    }
}
