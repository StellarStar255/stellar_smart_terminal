import SwiftUI
import Combine

// Priority is shared by the bell, the quick menu and the full pending list.
enum PaneSignal: Int, CaseIterable {
    case waiting, failed, done, output

    var color: UIColor {
        switch self {
        case .waiting: .systemOrange
        case .failed: .systemRed
        case .done: .systemGreen
        case .output: .systemYellow
        }
    }

    var title: String {
        switch self {
        case .waiting: "等待操作"
        case .failed: "失败或告警"
        case .done: "命令已完成"
        case .output: "新输出"
        }
    }
}

struct ReminderBadge: Equatable {
    var signal: PaneSignal?
    var waiting = 0

    var description: String? {
        if waiting > 0 { return "\(waiting) 个终端等待操作" }
        return signal?.title
    }
}

extension Link {
    func signal(for pane: Pane, pendingOnly: Bool = false) -> PaneSignal? {
        if pane.state == "waiting" { return .waiting }
        if pane.state == "failed" || (notice?.kind == "alert" && notice?.target == pane.id) { return .failed }
        // Do not infer success from a pause. A completed command stays green
        // in the picker, but only unread results need a shortcut in the bell.
        let unread = pane.unread && (pane.id != target || missingSession)
        if pane.state == "done" { return !pendingOnly || unread ? .done : nil }
        if unread || (!pendingOnly && pane.state == "output") { return .output }
        return nil
    }

    var reminderBadge: ReminderBadge {
        var badge = ReminderBadge()
        for pane in panes {
            guard let status = signal(for: pane, pendingOnly: true) else { continue }
            if status == .waiting { badge.waiting += 1 }
            if status.rawValue < (badge.signal?.rawValue ?? Int.max) { badge.signal = status }
        }
        return badge
    }

    var attentionPanes: [Pane] {
        var groups: [PaneSignal: [Pane]] = [:]
        for pane in panes {
            if let status = signal(for: pane, pendingOnly: true) {
                groups[status, default: []].append(pane)
            }
        }
        return PaneSignal.allCases.flatMap { groups[$0] ?? [] }
    }

    func chooseReminder(_ pane: Pane, signal expected: PaneSignal, from origin: MenuContext) {
        let live = panes.first { $0.id == pane.id && $0.session == pane.session }
        let matches = live.map { signal(for: $0, pendingOnly: true) == expected } ?? false
        guard acceptsMenu(origin, allowed: !sending && matches), let live else { return }
        if notice?.target == live.id { notice = nil }
        choose(live)
    }
}

extension Link {
    func attentionSummary(at date: Date) -> String {
        var waiting = 0, failed = 0, unknown = 0
        for peer in attentionComputers {
            guard let counts = summary(for: peer), !staleSummary(peer.pin, at: date) else {
                unknown += 1
                continue
            }
            waiting += counts.waiting
            failed += counts.failed
        }
        let suffix = unknown == 0 ? "" : " · \(unknown) 台待更新"
        return "待操作 \(waiting) · 失败 \(failed)" + suffix
    }

    func adjacentPane(_ movement: CGSize, recent: Bool = false) -> String? {
        let visited = Set(recentPanes.map(\.id) + [target])
        let panes = recent && visited.count > 1 ? self.panes.filter { visited.contains($0.id) } : self.panes
        guard panes.count > 1, abs(movement.width) >= 72, abs(movement.width) > 2 * abs(movement.height),
              let index = panes.firstIndex(where: { $0.id == target }) else { return nil }
        let delta = movement.width < 0 ? 1 : -1
        return panes[(index + panes.count + delta) % panes.count].id
    }

    func fillReply(_ text: String, for key: DraftKey) -> Bool {
        guard composerDestination == key, !text.isEmpty else { return false }
        draft = text
        return true
    }
}

struct ReplyBar: View {
    @ObservedObject var link: Link
    let edit: () -> Void
    static let defaults = "Yes\nNo\n继续\n确认"
    @AppStorage("phone.quickReplies") private var stored = ReplyBar.defaults
    @State private var customizing = false
    @State private var replacement: Replacement?

    private struct Replacement {
        let text: String
        let key: DraftKey
    }

    static func replies(_ value: String) -> [String] {
        var seen = Set<String>()
        return value.split(whereSeparator: { $0.isNewline }).map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty && seen.insert($0).inserted }
    }

    private func insert(_ item: Replacement) {
        if link.fillReply(item.text, for: item.key) { edit() }
    }

    var body: some View {
        HStack(spacing: 6) {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    ForEach(Self.replies(stored), id: \.self) { text in
                        Button {
                            guard let key = link.composerDestination else { return }
                            let item = Replacement(text: text, key: key)
                            if link.draft.isEmpty || link.draft == text { insert(item) }
                            else { replacement = item }
                        } label: {
                            Text(text).lineLimit(1).frame(maxWidth: 200).padding(.horizontal, 12)
                                .frame(height: 32).background(.thinMaterial, in: Capsule())
                        }.buttonStyle(.plain).accessibilityHint("只填入编辑框")
                    }
                }
            }
            Button { customizing = true } label: {
                Image(systemName: "pencil").frame(width: 38, height: 38)
            }.accessibilityLabel("自定义快捷回复")
        }
        .font(.subheadline)
        .sheet(isPresented: $customizing) { ReplyEditor(text: stored) { stored = $0 } }
        .alert("替换当前未发送的草稿？", isPresented: Binding(get: { replacement != nil }, set: { if !$0 { replacement = nil } }), presenting: replacement) { item in
            Button("替换", role: .destructive) { insert(item) }
            Button("取消", role: .cancel) {}
        } message: { item in Text(item.text + " · 仅填入，需手动发送") }
    }
}

private struct ReplyEditor: View {
    @State var text: String
    let save: (String) -> Void
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextEditor(text: $text).frame(minHeight: 180)
                        .autocorrectionDisabled().textInputAutocapitalization(.never)
                } footer: { Text("每行一条，所有电脑共用。仅填入编辑框，请勿保存密码。") }
                Button("恢复默认回复") { text = ReplyBar.defaults }
            }
            .navigationTitle("快捷回复").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("保存") {
                        save(ReplyBar.replies(text).joined(separator: "\n"))
                        dismiss()
                    }.disabled(ReplyBar.replies(text).isEmpty || text.utf8.count > 32768)
                }
            }
        }
    }
}

// Give UIKit one persistent anchor for each menu in the history toolbar.
private struct HistoryMenu: UIViewRepresentable {
    let title: String
    let actions: () -> [UIAction]

    func makeUIView(context: Context) -> UIButton {
        let button = UIButton(type: .system)
        button.setTitle(title, for: .normal)
        button.titleLabel?.font = .preferredFont(forTextStyle: .subheadline)
        button.titleLabel?.adjustsFontForContentSizeCategory = true
        button.showsMenuAsPrimaryAction = true
        button.menu = UIMenu(children: [UIDeferredMenuElement.uncached { [actions] complete in
            complete(actions())
        }])
        return button
    }

    func updateUIView(_ button: UIButton, context: Context) {}
}

// ScreenSearch reads a snapshot. Live output is sampled by its TimelineView.
// Only page changes and access revocation should invalidate the history UI.
@MainActor
private final class HistoryUpdates: ObservableObject {
    private var observation: AnyCancellable?

    init(_ link: Link) {
        observation = link.$history.map { $0?.revision }.removeDuplicates()
            .combineLatest(link.$canReadHistory.removeDuplicates(),
                           link.$loadingHistory.removeDuplicates(),
                           link.$historyError.removeDuplicates())
            .dropFirst()
            .sink { [weak self] _ in self?.objectWillChange.send() }
    }
}

struct ScreenSearch: View, Equatable {
    // The snapshot belongs to this presentation. TimelineView and HistoryUpdates
    // deliver changes without replacing the navigation stack on each live frame.
    static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.link === rhs.link && lhs.historyMode == rhs.historyMode && lhs.size == rhs.size
    }

    @State var snapshot: String
    let link: Link
    let historyMode: Bool
    @StateObject private var updates: HistoryUpdates

    init(snapshot: String, link: Link, historyMode: Bool, size: Double) {
        _snapshot = State(initialValue: historyMode ? link.history?.text ?? "" : snapshot)
        self.link = link
        self.historyMode = historyMode
        self.size = size
        _updates = StateObject(wrappedValue: HistoryUpdates(link))
    }
    @State private var jumpNotice = ""
    @State private var jumpRange: NSRange?
    @State private var searchingOlder = false
    @State private var revision = UUID()
    @State private var generation: UUID?
    @State private var focus = 0

    @State private var matchCase = false
    @State private var regex = false
    @State private var preview = false
    @State private var searchError = ""
    @State private var searchTask: Task<Void, Never>?
    @State private var selectingLines = false
    @State private var readingCommands = false
    @Environment(\.dynamicTypeSize) private var typeSize

    private func navigate(_ step: Int) {
        searchingOlder = false
        jumpRange = nil
        jumpNotice = ""
        if !ranges.isEmpty { index = (index + step + ranges.count) % ranges.count }
        focus += 1
    }

    private func findEarlier() {
        jumpRange = nil
        jumpNotice = ""
        searchingOlder = true
        link.loadHistory()
    }

    private func updatePage() {
        guard let page = link.history else {
            searchTask?.cancel()
            searchTask = nil
            snapshot = ""
            revision = UUID()
            generation = nil
            ranges = []
            jumpRange = nil
            searchingOlder = false
            return
        }
        guard revision != page.revision else { return }
        // Pages of a generation only prepend complete lines, even at the cap.
        let prepend = generation == page.generation
        let shift = page.text.utf16.count - snapshot.utf16.count
        let previous = prepend && ranges.indices.contains(index) ? ranges[index].location + shift : nil
        revision = page.revision
        generation = page.generation
        snapshot = page.text
        if prepend, shift >= 0, let old = jumpRange {
            jumpRange = NSRange(location: old.location + shift, length: old.length)
        } else { jumpRange = nil; jumpNotice = "" }
        search(previous: previous, shift: shift, hasMore: !page.before.isEmpty)
    }

    private func search(previous: Int? = nil, shift: Int = 0, hasMore: Bool = false) {
        searchTask?.cancel()
        searchTask = nil
        ranges = []
        index = 0
        searchError = ""
        guard !query.isEmpty else { return }
        let text = snapshot, term = query, exact = matchCase, pattern = regex
        searchTask = Task {
            if shift == 0 {
                do { try await Task.sleep(for: .milliseconds(140)) } catch { return }
            }
            let worker = Task.detached(priority: .userInitiated) {
                Self.scan(text, query: term, matchCase: exact, regex: pattern)
            }
            let result = await withTaskCancellationHandler(operation: { await worker.value }, onCancel: { worker.cancel() })
            guard !Task.isCancelled else { return }
            searchTask = nil
            searchError = result.error
            ranges = result.hits
            index = previous.flatMap { location in ranges.firstIndex { $0.location == location } } ?? 0
            if shift == 0 { focus += 1 }
            if !searchError.isEmpty { searchingOlder = false }
            guard searchingOlder else { return }
            if let found = ranges.lastIndex(where: { $0.location < shift }) {
                index = found
                searchingOlder = false
                focus += 1
            } else if !hasMore || shift <= 0 {
                searchingOlder = false
                jumpNotice = "更早的已加载内容中无匹配"
            } else { link.loadHistory() }
        }
    }
    let size: Double
    @State private var query = ""
    @State private var ranges: [NSRange] = []
    @State private var index = 0
    @Environment(\.dismiss) private var dismiss

    nonisolated static func scan(_ text: String, query: String, matchCase: Bool, regex: Bool) -> (hits: [NSRange], error: String) {
        guard !query.isEmpty else { return ([], "") }
        let source = text as NSString
        var result: [NSRange] = []
        if regex {
            guard query.utf8.count <= 1024 else { return ([], "正则表达式过长") }
            let options: NSRegularExpression.Options = matchCase ? [.anchorsMatchLines] : [.anchorsMatchLines, .caseInsensitive]
            guard let expression = try? NSRegularExpression(pattern: query, options: options) else {
                return ([], "正则表达式格式有误")
            }
            let deadline = ContinuousClock.now.advanced(by: .seconds(2))
            var timedOut = false
            expression.enumerateMatches(in: text, options: [.reportProgress],
                                        range: NSRange(location: 0, length: source.length)) { hit, _, stop in
                if Task.isCancelled || ContinuousClock.now > deadline {
                    timedOut = true
                    stop.pointee = true
                } else if let hit, hit.range.length > 0 { result.append(hit.range) }
            }
            return timedOut ? ([], "搜索超时，请简化正则表达式") : (result, "")
        }
        var offset = 0
        while offset < source.length && !Task.isCancelled {
            let range = source.range(of: query, options: matchCase ? [] : .caseInsensitive,
                                     range: NSRange(location: offset, length: source.length - offset))
            guard range.location != NSNotFound, range.length > 0 else { break }
            result.append(range)
            offset = NSMaxRange(range)
        }
        return (result, "")
    }

    private var searchOptions: some View {
        StableMenu(state: [ranges.isEmpty, matchCase, regex, preview]) {
            Menu {
                Button("第一处匹配") { index = 0; navigate(0) }.disabled(ranges.isEmpty)
                Button("最后一处匹配") { index = ranges.count - 1; navigate(0) }.disabled(ranges.isEmpty)
                Toggle("区分大小写", isOn: $matchCase)
                Toggle("正则表达式", isOn: $regex)
                Toggle("预览上下文", isOn: $preview)
            } label: {
                Image(systemName: matchCase || regex || preview ? "line.3.horizontal.decrease.circle.fill" : "line.3.horizontal.decrease.circle")
                    .frame(width: 36, height: 44)
            }.accessibilityLabel("搜索选项")
        }.equatable()
    }

    private var contextText: String {
        guard ranges.indices.contains(index) else { return "" }
        let hit = ranges[index]
        let source = snapshot as NSString
        let start = max(0, hit.location - 60)
        let end = min(source.length, hit.location + min(hit.length, 100) + 60)
        return source.substring(with: source.rangeOfComposedCharacterSequences(for: NSRange(location: start, length: end - start)))
    }

    private func copyOutput(_ output: String) {
        guard link.canReadHistory else { return }
        guard !output.isEmpty else { jumpNotice = "命令标记后没有输出"; return }
        UIPasteboard.general.setItems([["public.utf8-plain-text": output]], options: [.localOnly: true])
        jumpNotice = "已复制标记后的输出，可能包含提示符"
    }

    @ViewBuilder private var commandReader: some View {
        NavigationStack {
            if let page = link.history, link.canReadHistory {
                List(page.commands.reversed(), id: \.self) { row in
                    NavigationLink {
                        ScrollView {
                            Text(page.output(after: row)).font(.system(.body, design: .monospaced))
                                .frame(maxWidth: .infinity, alignment: .leading).padding().textSelection(.enabled)
                        }
                        .navigationTitle(page.rows[row]).navigationBarTitleDisplayMode(.inline)
                        .toolbar { Button("复制输出") { copyOutput(page.output(after: row)); readingCommands = false } }
                    } label: { Text(page.rows[row]).font(.system(.body, design: .monospaced)).lineLimit(3) }
                }
                .navigationTitle("已加载的命令段").navigationBarTitleDisplayMode(.inline)
                .toolbar { Button("完成") { readingCommands = false } }
            }
        }
    }

    enum Destination: String, CaseIterable {
        case command = "最近命令", error = "最近错误", prompt = "等待输入"
    }

    static func destination(_ kind: Destination, in page: Link.History) -> Int? {
        switch kind {
        case .command: return page.commands.last
        case .error:
            return page.rows.lastIndex { row in
                row.range(of: #"(?i)\b(error|failed|fatal|exception|traceback|panic)\b|错误|失败|异常"#,
                          options: .regularExpression) != nil
            }
        case .prompt:
            return page.rows.lastIndex { row in
                row.range(of: #"(?i)\[y/n\]|\(y/n\)|password:|press (enter|return)|请输入|是否继续|确认继续"#,
                          options: .regularExpression) != nil
            }
        }
    }

    private func jump(_ kind: Destination) {
        guard let page = link.history, let row = Self.destination(kind, in: page) else {
            jumpNotice = "已加载内容中未找到匹配行"
            return
        }
        // A page may have arrived while the menu was open. Match the text
        // and UTF-16 offsets to the same page before applying a jump.
        if revision != page.revision { updatePage() }
        jumpNotice = kind == .command ? "按电脑端命令标记定位" : "按行内文字匹配，可能不准确"
        searchingOlder = false
        focus += 1
        let offset = page.rows.prefix(row).reduce(0) { $0 + $1.utf16.count + 1 }
        jumpRange = NSRange(location: offset, length: page.rows[row].utf16.count)
    }

    @ViewBuilder private var historyControls: some View {
        ViewThatFits(in: .horizontal) {
            historyActions
            ScrollView(.horizontal) { historyActions.fixedSize(horizontal: true, vertical: false) }
        }
        historyDetails
    }

    private var historyActions: some View {
        HStack {
            if link.loadingHistory { ProgressView() }
            if searchingOlder {
                Button("停止查找") { searchingOlder = false }
            } else if let page = link.history {
                if !page.before.isEmpty {
                    Button("加载更早内容") { link.loadHistory() }.disabled(link.loadingHistory)
                }
                Spacer()
                HistoryMenu(title: "命令") {
                    let version = link.history?.revision
                    let origin = link.menuContext
                    let empty = link.history?.commands.isEmpty != false
                    @MainActor func currentPage() -> Bool {
                        guard link.canReadHistory, link.menuContext == origin, link.history?.revision == version else {
                            jumpNotice = "历史已更新，请重新选择命令"
                            return false
                        }
                        return true
                    }
                    return [
                        UIAction(title: "分段阅读", attributes: empty ? .disabled : []) { _ in
                            if currentPage() { readingCommands = true }
                        },
                        UIAction(title: "复制最近命令输出") { _ in
                            guard currentPage() else { return }
                            if let current = link.history, let row = current.commands.last {
                                copyOutput(current.output(after: row))
                            } else { jumpNotice = "没有命令标记，请先加载更早内容" }
                        }
                    ]
                }.fixedSize()
                HistoryMenu(title: "跳转") {
                    let origin = link.menuContext
                    return Destination.allCases.map { kind in
                        UIAction(title: kind.rawValue) { _ in
                            if link.canReadHistory && link.menuContext == origin { jump(kind) }
                            else { jumpNotice = "终端已变化，请重新打开历史" }
                        }
                    }
                }.fixedSize()
            }
            Spacer()
            Button("刷新") { link.loadHistory(refresh: true) }.disabled(link.loadingHistory)
        }.font(.subheadline)
    }

    @ViewBuilder private var historyDetails: some View {
        if let page = link.history {
            HStack {
                Text("已加载 \(page.rows.count) 行" + (page.limited ? " · 已达阅读上限" : page.before.isEmpty ? " · 已到开头" : ""))
                Spacer()
                if !query.isEmpty && !page.before.isEmpty && !searchingOlder {
                    Button("查找更早匹配", action: findEarlier).disabled(link.loadingHistory || searchTask != nil || !searchError.isEmpty)
                }
            }.font(.caption)
        }
        if !link.historyError.isEmpty {
            Text(link.historyError).font(.caption).foregroundStyle(.secondary)
        } else if !jumpNotice.isEmpty {
            Text(jumpNotice).font(.caption).foregroundStyle(.secondary)
        }
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 4) {
                let layout = typeSize.isAccessibilitySize ? AnyLayout(VStackLayout()) : AnyLayout(HStackLayout())
                layout {
                    TextField(historyMode ? "搜索已加载的历史" : "搜索当前屏幕", text: $query)
                        .autocorrectionDisabled().textInputAutocapitalization(.never)
                        .textFieldStyle(.roundedBorder)
                        .onSubmit { navigate(1) }
                    HStack(spacing: 4) {
                        searchOptions
                        if searchTask != nil { ProgressView() } else if !query.isEmpty {
                            Text(ranges.isEmpty ? "无匹配" : "\(index + 1)/\(ranges.count)").monospacedDigit().font(.caption)
                            Button { navigate(-1) } label: {
                                Image(systemName: "chevron.up").frame(width: 34, height: 44)
                            }.disabled(ranges.isEmpty).accessibilityLabel("上一处")
                            Button { navigate(1) } label: {
                                Image(systemName: "chevron.down").frame(width: 34, height: 44)
                            }.disabled(ranges.isEmpty).accessibilityLabel("下一处")
                        }
                    }
                }
                if !searchError.isEmpty { Text(searchError).font(.caption).foregroundStyle(.orange) }
                if preview && !contextText.isEmpty {
                    Text(contextText).font(.caption.monospaced()).lineLimit(4).truncationMode(.middle)
                        .frame(maxWidth: .infinity, alignment: .leading).padding(6).background(.thinMaterial)
                }
                if historyMode {
                    historyControls
                } else {
                    TimelineView(.periodic(from: .now, by: 1)) { _ in
                        if let text = link.latestScreen, !text.utf8.elementsEqual(snapshot.utf8) {
                            Button("有新输出，搜索最新内容") {
                                guard let current = link.latestScreen else { return }
                                index = 0
                                revision = UUID()
                                snapshot = current
                                search()
                            }.font(.footnote)
                        }
                    }
                }
                HighlightedSnapshot(text: snapshot, revision: revision, size: size, ranges: jumpRange.map { [$0] } ?? ranges,
                                    index: jumpRange == nil ? index : 0, focus: focus)
                    .id(generation)
            }
            .padding(.horizontal)
            .onAppear { if historyMode && link.history == nil { link.loadHistory() } }
            .onChange(of: link.canReadHistory) { _, allowed in
                if historyMode && !allowed { snapshot = ""; dismiss() }
            }
            .onChange(of: link.history?.revision, initial: true) { _, _ in
                if historyMode { updatePage() }
            }
            .onChange(of: link.historyError) { _, error in
                if !error.isEmpty { searchingOlder = false }
            }
            .sheet(isPresented: $readingCommands) { commandReader }
            .onDisappear { searchingOlder = false; searchTask?.cancel() }
            .navigationTitle(historyMode ? "终端回滚历史" : "搜索与选取文字").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                Button("按行复制") { selectingLines = true }.disabled(snapshot.isEmpty)
                Button("完成") { dismiss() }
            }
            .sheet(isPresented: $selectingLines) {
                if !historyMode || link.canReadHistory { OutputLines(snapshot) }
            }
            .onChange(of: [query, String(matchCase), String(regex)]) { _, _ in
                jumpNotice = ""
                index = 0
                searchingOlder = false
                jumpRange = nil
                focus += 1
                search()
            }
        }
    }
}

struct HighlightedSnapshot: UIViewRepresentable {
    let text: String
    let revision: UUID
    let size: Double
    let ranges: [NSRange]
    let index: Int
    let focus: Int

    final class Coordinator {
        var ranges: [NSRange]?
        var index = -1
        var focus = -1
        var revision: UUID?
        var text = ""
    }
    func makeCoordinator() -> Coordinator { Coordinator() }
    func makeUIView(context: Context) -> UITextView {
        // TextKit 2 estimates unlaid paragraphs. A prepended page can
        // otherwise move by several rows when UIKit refines the estimate.
        let view = UITextView(usingTextLayoutManager: false)
        view.isEditable = false
        view.isSelectable = true
        view.backgroundColor = .clear
        view.keyboardDismissMode = .interactive
        view.font = .monospacedSystemFont(ofSize: size, weight: .regular)
        view.textColor = .label
        return view
    }

    func updateUIView(_ view: UITextView, context: Context) {
        let cache = context.coordinator
        // Canonically equivalent strings can put the same hit at different UTF-16 offsets.
        let changed = cache.revision != revision
        guard changed || cache.ranges != ranges || cache.index != index || cache.focus != focus else { return }
        let shouldFocus = cache.focus != focus
        let preserve = changed && !shouldFocus && !cache.text.isEmpty &&
            text.utf8.suffix(cache.text.utf8.count).elementsEqual(cache.text.utf8)
        if changed {
            let shift = text.utf16.count - view.textStorage.length
            let selection = view.selectedRange
            let offset = view.contentOffset
            let anchor = view.closestPosition(to: CGPoint(x: view.textContainerInset.left + 6, y: offset.y + 10))
            let row = anchor.map { view.offset(from: view.beginningOfDocument, to: $0) }
            let y = anchor.map { view.caretRect(for: $0).minY } ?? 0
            view.text = text
            if preserve, let row, let pos = view.position(from: view.beginningOfDocument, offset: row + shift) {
                if selection.length > 0 {
                    view.selectedRange = NSRange(location: selection.location + shift, length: selection.length)
                }
                view.layoutManager.ensureLayout(for: view.textContainer)
                view.layoutIfNeeded()
                view.setContentOffset(CGPoint(x: offset.x, y: offset.y + view.caretRect(for: pos).minY - y), animated: false)
            }
            cache.revision = revision
            cache.text = text
            cache.ranges = nil
        }
        cache.focus = focus
        let storage = view.textStorage
        func fits(_ range: NSRange) -> Bool {
            range.location >= 0 && range.location <= storage.length &&
                range.length >= 0 && range.length <= storage.length - range.location
        }
        storage.beginEditing()
        if cache.ranges != ranges {
            storage.removeAttribute(.backgroundColor, range: NSRange(location: 0, length: storage.length))
            // Keep every result navigable without styling thousands of
            // individual spaces when searching a large history snapshot.
            for range in ranges.prefix(1000) where fits(range) {
                storage.addAttribute(.backgroundColor, value: UIColor.systemYellow.withAlphaComponent(0.25), range: range)
            }
        } else if ranges.indices.contains(cache.index), fits(ranges[cache.index]) {
            if cache.index >= 1000 {
                storage.removeAttribute(.backgroundColor, range: ranges[cache.index])
            } else {
                storage.addAttribute(.backgroundColor, value: UIColor.systemYellow.withAlphaComponent(0.25), range: ranges[cache.index])
            }
        }
        let valid = ranges.indices.contains(index) && fits(ranges[index])
        if valid {
            storage.addAttribute(.backgroundColor, value: UIColor.systemOrange.withAlphaComponent(0.75), range: ranges[index])
        }
        storage.endEditing()
        cache.ranges = ranges
        cache.index = index
        guard shouldFocus, valid else { return }
        let target = ranges[index]
        DispatchQueue.main.async { [weak view] in
            guard let view, view.window != nil, cache.revision == revision, cache.focus == focus, cache.index == index,
                  let current = cache.ranges, current.indices.contains(index), current[index] == target else { return }
            view.layoutIfNeeded()
            guard let position = view.position(from: view.beginningOfDocument, offset: target.location) else { return }
            let line = view.caretRect(for: position)
            let first = -view.adjustedContentInset.top
            let last = view.contentSize.height - view.bounds.height + view.adjustedContentInset.bottom
            let offset = max(first, min(last, line.midY - view.bounds.height / 2))
            view.setContentOffset(CGPoint(x: 0, y: offset), animated: false)
        }
    }
}

enum OutputTargets {
    private static let web = try? NSRegularExpression(pattern: #"(?i)https?://[^\s<>"']+"#)
    // Quoted filenames, escaped spaces, drive letters and UNC shares.
    private static let path = try? NSRegularExpression(pattern: #"""
    (?x)
    "(?:[A-Za-z]:[\\/]|\\\\|/|~/|\.\.?/)[^"]+" |
    '(?:[A-Za-z]:[\\/]|\\\\|/|~/|\.\.?/)[^']+' |
    (?<![\w:/\\])(?:[A-Za-z]:[\\/]|\\\\|/|~/|\.\.?/)(?:\\\x20|[^\s"'<>,;])+
    """#)

    static func links(_ row: String) -> [URL] {
        guard row.utf8.count <= 16384, let web else { return [] }
        let text = row as NSString
        var seen = Set<URL>()
        return web.matches(in: row, range: NSRange(location: 0, length: text.length)).compactMap { match in
            var raw = text.substring(with: match.range)
            var extra = raw.filter { $0 == ")" }.count - raw.filter { $0 == "(" }.count
            while let last = raw.last, ".,;!?。，；！".contains(last) || (last == ")" && extra > 0) {
                if raw.removeLast() == ")" { extra -= 1 }
            }
            guard let url = URL(string: raw), url.host != nil, seen.insert(url).inserted else { return nil }
            return url
        }
    }

    static func paths(_ row: String) -> [String] {
        let text = row as NSString
        guard row.utf8.count <= 16384, let web, let path else { return [] }
        let range = NSRange(location: 0, length: text.length)
        let urls = web.matches(in: row, range: range)
        var seen = Set<String>()
        return path.matches(in: row, range: range).compactMap { match in
            guard !urls.contains(where: { NSIntersectionRange($0.range, match.range).length > 0 }) else { return nil }
            var value = text.substring(with: match.range)
            if value.first == "\"" || value.first == "'" { value = String(value.dropFirst().dropLast()) }
            else { value = value.replacingOccurrences(of: "\\ ", with: " ") }
            return seen.insert(value).inserted ? value : nil
        }
    }
}

enum OutputSelection {
    static func range(_ start: Int, _ end: Int) -> ClosedRange<Int> {
        min(start, end)...max(start, end)
    }

    static func text(_ rows: [String], selected: Set<Int>) -> String {
        selected.sorted().map { rows[$0] }.joined(separator: "\n")
    }
}

struct OutputLines: View {
    private let rows: [String]
    @State private var selected = Set<Int>()
    @State private var anchor: Int?
    @State private var copied = false
    @Environment(\.dismiss) private var dismiss
    private let focus: Int?
    init(_ text: String, focus: Int? = nil) {
        rows = text.components(separatedBy: "\n")
        self.focus = focus
    }

    private func copy(_ value: String) {
        UIPasteboard.general.setItems([["public.utf8-plain-text": value]], options: [.localOnly: true])
        copied = true
    }

    @ViewBuilder private func actions(_ i: Int) -> some View {
        let row = rows[i]
        Button("复制此行") { copy(row) }
        if let anchor, anchor != i {
            let span = OutputSelection.range(anchor, i)
            Button("复制到此行（共 \(span.count) 行）") {
                selected = Set(span)
                self.anchor = nil
                copy(OutputSelection.text(rows, selected: selected))
            }
        }
        Button("从此行开始选择") {
            selected = [i]
            anchor = i
            copied = false
        }
        ForEach(OutputTargets.links(row), id: \.self) { url in
            SwiftUI.Link("打开 " + url.absoluteString, destination: url)
            Button("复制链接 " + url.absoluteString) { copy(url.absoluteString) }
        }
        ForEach(OutputTargets.paths(row), id: \.self) { path in
            Button("复制路径 " + path) { copy(path) }
        }
        if row.range(of: #"(?i)\b(error|failed|fatal|exception|traceback|panic)\b|错误|失败|异常"#,
                     options: .regularExpression) != nil {
            Button("复制错误及上下两行") {
                copy(rows[max(0, i-2)...min(rows.count-1, i+2)].joined(separator: "\n"))
            }
        }
    }

    var body: some View {
        NavigationStack {
            ScrollViewReader { proxy in
                List {
                    if let focus, rows.indices.contains(focus) {
                        Section("所选行") {
                            Text(rows[focus]).font(.system(.footnote, design: .monospaced))
                            actions(focus)
                        }
                    }
                    ForEach(rows.indices, id: \.self) { i in
                        Button {
                            copied = false
                            if let anchor {
                                selected = Set(OutputSelection.range(anchor, i))
                                self.anchor = nil
                            } else if !selected.insert(i).inserted { selected.remove(i) }
                        } label: {
                            HStack(alignment: .top) {
                                Image(systemName: selected.contains(i) ? "checkmark.circle.fill" : "circle")
                                Text(rows[i].isEmpty ? " " : rows[i]).font(.system(.footnote, design: .monospaced))
                                    .foregroundStyle(.primary)
                            }.frame(maxWidth: .infinity, alignment: .leading).contentShape(Rectangle())
                        }.contextMenu { actions(i) }.id(i)
                    }
                }
                .onChange(of: anchor) { _, start in
                    if let start { proxy.scrollTo(start, anchor: .center) }
                }
            }
            .navigationTitle(anchor != nil ? "点选结束行" : copied ? "已复制" : "点选多行，长按查看操作")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                Button("完成") { dismiss() }
                if !selected.isEmpty {
                    Button("清空选择") { anchor = nil; selected.removeAll(); copied = false }
                }
                Button("复制 \(selected.count) 行") {
                    anchor = nil
                    copy(OutputSelection.text(rows, selected: selected))
                }.disabled(selected.isEmpty)
            }
        }.privacySensitive()
    }
}
