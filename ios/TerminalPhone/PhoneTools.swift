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
    let latest: () -> String?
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

    var body: some View {
        NavigationStack {
            VStack(spacing: 4) {
                HStack {
                    TextField("搜索当前屏幕", text: $query)
                        .autocorrectionDisabled().textInputAutocapitalization(.never)
                        .textFieldStyle(.roundedBorder)
                        .onSubmit { if !ranges.isEmpty { index = (index + 1) % ranges.count } }
                    if !query.isEmpty {
                        Text(ranges.isEmpty ? "无匹配" : "\(index + 1)/\(ranges.count)").monospacedDigit().font(.caption)
                        Button { index = (index + ranges.count - 1) % ranges.count } label: {
                            Image(systemName: "chevron.up").frame(width: 34, height: 44)
                        }.disabled(ranges.isEmpty).accessibilityLabel("上一处")
                        Button { index = (index + 1) % ranges.count } label: {
                            Image(systemName: "chevron.down").frame(width: 34, height: 44)
                        }.disabled(ranges.isEmpty).accessibilityLabel("下一处")
                    }
                }
                // Frozen output does not invalidate the entire console for each frame.
                TimelineView(.periodic(from: .now, by: 1)) { _ in
                    if let text = latest(), text != snapshot {
                        Button("有新输出，搜索最新内容") {
                            guard let current = latest() else { return }
                            index = 0
                            ranges = Self.matches(current, query: query)
                            snapshot = current
                        }.font(.footnote)
                    }
                }
                HighlightedSnapshot(text: snapshot, size: size, ranges: ranges, index: index)
                    .id(snapshot)
            }
            .padding(.horizontal)
            .navigationTitle("搜索与选取文字").navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("完成") { dismiss() } }
            .onChange(of: query) { _, value in
                index = 0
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

    final class Coordinator {
        var ranges: [NSRange]?
        var index = -1
    }
    func makeCoordinator() -> Coordinator { Coordinator() }
    func makeUIView(context: Context) -> UITextView {
        let view = UITextView()
        view.isEditable = false
        view.isSelectable = true
        view.backgroundColor = .clear
        view.keyboardDismissMode = .interactive
        view.font = .monospacedSystemFont(ofSize: size, weight: .regular)
        view.textColor = .label
        view.text = text
        return view
    }

    func updateUIView(_ view: UITextView, context: Context) {
        let cache = context.coordinator
        guard cache.ranges != ranges || cache.index != index else { return }
        let storage = view.textStorage
        storage.beginEditing()
        if cache.ranges != ranges {
            storage.removeAttribute(.backgroundColor, range: NSRange(location: 0, length: storage.length))
            for range in ranges {
                storage.addAttribute(.backgroundColor, value: UIColor.systemYellow.withAlphaComponent(0.25), range: range)
            }
        } else if ranges.indices.contains(cache.index) {
            storage.addAttribute(.backgroundColor, value: UIColor.systemYellow.withAlphaComponent(0.25), range: ranges[cache.index])
        }
        if ranges.indices.contains(index) {
            storage.addAttribute(.backgroundColor, value: UIColor.systemOrange.withAlphaComponent(0.75), range: ranges[index])
        }
        storage.endEditing()
        cache.ranges = ranges
        cache.index = index
        if ranges.indices.contains(index) { view.scrollRangeToVisible(ranges[index]) }
    }
}
