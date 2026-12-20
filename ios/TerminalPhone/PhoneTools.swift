import SwiftUI

extension Link {
    var attentionPanes: [Pane] {
        panes.filter { $0.state == "waiting" } +
        panes.filter { $0.state == "failed" } +
        panes.filter { $0.unread && $0.state != "waiting" && $0.state != "failed" }
    }

    func adjacentPane(_ movement: CGSize) -> String? {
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

struct ScreenSearch: View {
    @State var snapshot: String
    @ObservedObject var link: Link
    let historyMode: Bool
    @State private var jumpNotice = ""
    @State private var jumpRange: NSRange?
    @State private var searchingOlder = false
    @State private var generation: UUID?
    @State private var focus = 0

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
            snapshot = ""
            ranges = []
            jumpRange = nil
            searchingOlder = false
            return
        }
        let prepend = generation == page.generation
        let shift = page.text.utf16.count - snapshot.utf16.count
        let previous = prepend && ranges.indices.contains(index) ? ranges[index].location + shift : nil
        generation = page.generation
        snapshot = page.text
        ranges = Self.matches(snapshot, query: query)
        index = previous.flatMap { location in ranges.firstIndex { $0.location == location } } ?? 0
        if prepend, let old = jumpRange {
            jumpRange = NSRange(location: old.location + shift, length: old.length)
        } else { jumpRange = nil; jumpNotice = "" }
        if searchingOlder {
            if let found = ranges.lastIndex(where: { $0.location < shift }) {
                index = found
                searchingOlder = false
                focus += 1
            } else if page.before.isEmpty || shift <= 0 {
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

    static func matches(_ text: String, query: String) -> [NSRange] {
        guard !query.isEmpty else { return [] }
        let source = text as NSString
        var result: [NSRange] = []
        var offset = 0
        while offset < source.length {
            let range = source.range(of: query, options: .caseInsensitive,
                                     range: NSRange(location: offset, length: source.length - offset))
            guard range.location != NSNotFound, range.length > 0 else { break }
            result.append(range)
            offset = NSMaxRange(range)
        }
        return result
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
        jumpNotice = kind == .command ? "按电脑端命令标记定位" : "按行内文字匹配，可能不准确"
        searchingOlder = false
        focus += 1
        let offset = page.rows.prefix(row).reduce(0) { $0 + $1.utf16.count + 1 }
        jumpRange = NSRange(location: offset, length: page.rows[row].utf16.count)
    }

    @ViewBuilder private var historyControls: some View {
        HStack {
            if link.loadingHistory { ProgressView() }
            if searchingOlder {
                Button("停止查找") { searchingOlder = false }
            } else if let page = link.history {
                if !page.before.isEmpty {
                    Button("加载更早内容") { link.loadHistory() }.disabled(link.loadingHistory)
                }
                Spacer()
                Menu("跳转") {
                    ForEach(Destination.allCases, id: \.self) { kind in
                        Button(kind.rawValue) { jump(kind) }
                    }
                }
            }
            Spacer()
            Button("刷新") { link.loadHistory(refresh: true) }.disabled(link.loadingHistory)
        }.font(.subheadline)
        if let page = link.history {
            HStack {
                Text("已加载 \(page.rows.count) 行" + (page.limited ? " · 已达阅读上限" : page.before.isEmpty ? " · 已到开头" : ""))
                Spacer()
                if !query.isEmpty && !page.before.isEmpty && !searchingOlder {
                    Button("查找更早匹配", action: findEarlier).disabled(link.loadingHistory)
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
                HStack {
                    TextField(historyMode ? "搜索已加载的历史" : "搜索当前屏幕", text: $query)
                        .autocorrectionDisabled().textInputAutocapitalization(.never)
                        .textFieldStyle(.roundedBorder)
                        .onSubmit { navigate(1) }
                    if !query.isEmpty {
                        Text(ranges.isEmpty ? "无匹配" : "\(index + 1)/\(ranges.count)").monospacedDigit().font(.caption)
                        Button { navigate(-1) } label: {
                            Image(systemName: "chevron.up").frame(width: 34, height: 44)
                        }.disabled(ranges.isEmpty).accessibilityLabel("上一处")
                        Button { navigate(1) } label: {
                            Image(systemName: "chevron.down").frame(width: 34, height: 44)
                        }.disabled(ranges.isEmpty).accessibilityLabel("下一处")
                    }
                }
                if historyMode {
                    historyControls
                } else {
                    TimelineView(.periodic(from: .now, by: 1)) { _ in
                        if let text = link.latestScreen, text != snapshot {
                            Button("有新输出，搜索最新内容") {
                                guard let current = link.latestScreen else { return }
                                index = 0
                                ranges = Self.matches(current, query: query)
                                snapshot = current
                            }.font(.footnote)
                        }
                    }
                }
                HighlightedSnapshot(text: snapshot, size: size, ranges: jumpRange.map { [$0] } ?? ranges,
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
            .onDisappear { searchingOlder = false }
            .navigationTitle(historyMode ? "终端回滚历史" : "搜索与选取文字").navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("完成") { dismiss() } }
            .onChange(of: query) { _, value in
                jumpNotice = ""
                index = 0
                searchingOlder = false
                jumpRange = nil
                focus += 1
                ranges = Self.matches(snapshot, query: value)
            }
        }
    }
}

private struct HighlightedSnapshot: UIViewRepresentable {
    let text: String
    let size: Double
    let ranges: [NSRange]
    let index: Int
    let focus: Int

    final class Coordinator {
        var ranges: [NSRange]?
        var index = -1
        var focus = -1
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
        let changed = cache.text != text
        guard changed || cache.ranges != ranges || cache.index != index || cache.focus != focus else { return }
        let preserve = changed && cache.focus == focus && !cache.text.isEmpty && text.hasSuffix(cache.text)
        if changed {
            let shift = text.utf16.count - cache.text.utf16.count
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
            cache.text = text
            cache.ranges = nil
        }
        cache.focus = focus
        let storage = view.textStorage
        storage.beginEditing()
        if cache.ranges != ranges {
            storage.removeAttribute(.backgroundColor, range: NSRange(location: 0, length: storage.length))
            // Keep every result navigable without styling thousands of
            // individual spaces when searching a large history snapshot.
            for range in ranges.prefix(1000) {
                storage.addAttribute(.backgroundColor, value: UIColor.systemYellow.withAlphaComponent(0.25), range: range)
            }
        } else if ranges.indices.contains(cache.index), cache.index >= 1000 {
            storage.removeAttribute(.backgroundColor, range: ranges[cache.index])
        } else if ranges.indices.contains(cache.index) {
            storage.addAttribute(.backgroundColor, value: UIColor.systemYellow.withAlphaComponent(0.25), range: ranges[cache.index])
        }
        if ranges.indices.contains(index) {
            storage.addAttribute(.backgroundColor, value: UIColor.systemOrange.withAlphaComponent(0.75), range: ranges[index])
        }
        storage.endEditing()
        cache.ranges = ranges
        cache.index = index
        guard !preserve, ranges.indices.contains(index) else { return }
        let target = ranges[index]
        DispatchQueue.main.async { [weak view] in
            guard let view, view.window != nil, cache.index == index,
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
