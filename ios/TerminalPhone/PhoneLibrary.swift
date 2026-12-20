import SwiftUI
import CryptoKit

// Only explicit composer drafts are persisted. Direct terminal keystrokes never enter this store.
struct DraftKey: Hashable {
    let computer: String
    let pane: String
    let persistent: Bool
}

struct SavedDraft: Identifiable {
    let id: String
    let computer: String
    let project: String
    let text: String
    let modified: Date
}

enum DraftStore {
    private struct Record: Codable {
        let project: String
        let text: String
    }

    private static func record(_ url: URL) throws -> Record {
        let data = try Data(contentsOf: url)
        if data.starts(with: Data("bplist00".utf8)),
           let saved = try? PropertyListDecoder().decode(Record.self, from: data) { return saved }
        // Earlier versions wrote UTF-8 text with no terminal metadata.
        guard let text = String(data: data, encoding: .utf8) else { throw CocoaError(.fileReadCorruptFile) }
        return Record(project: "旧版草稿", text: text)
    }

    static func list(_ computer: String) throws -> [SavedDraft] {
        let prefix = digest(computer) + "-"
        let urls = try FileManager.default.contentsOfDirectory(at: directory(), includingPropertiesForKeys: [.contentModificationDateKey])
        return try urls.filter { $0.lastPathComponent.hasPrefix(prefix) }.map { url in
            let saved = try record(url)
            let date = try url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate ?? .distantPast
            return SavedDraft(id: url.lastPathComponent, computer: computer, project: saved.project, text: saved.text, modified: date)
        }.sorted { $0.modified > $1.modified }
    }

    static func delete(_ draft: SavedDraft) throws {
        let url = try directory().appendingPathComponent(draft.id)
        guard try record(url).text == draft.text else { throw CocoaError(.fileWriteFileExists) }
        try FileManager.default.removeItem(at: url)
    }

    static func identifier(_ key: DraftKey) -> String {
        digest(key.computer) + "-" + digest(key.pane)
    }

    private static func directory() throws -> URL {
        var url = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                             appropriateFor: nil, create: true).appendingPathComponent("Drafts", isDirectory: true)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try url.setResourceValues(values)
        return url
    }

    private static func digest(_ text: String) -> String {
        SHA256.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    private static func file(_ key: DraftKey) throws -> URL {
        try directory().appendingPathComponent(identifier(key))
    }

    static func clear(_ pin: String) throws {
        let prefix = digest(pin) + "-"
        for file in try FileManager.default.contentsOfDirectory(at: directory(), includingPropertiesForKeys: nil)
            where file.lastPathComponent.hasPrefix(prefix) {
            try FileManager.default.removeItem(at: file)
        }
    }

    static func read(_ key: DraftKey) throws -> String {
        let url = try file(key)
        guard FileManager.default.fileExists(atPath: url.path) else { return "" }
        return try record(url).text
    }

    static func write(_ text: String, key: DraftKey, project: String) throws {
        let url = try file(key)
        if text.isEmpty {
            if FileManager.default.fileExists(atPath: url.path) { try FileManager.default.removeItem(at: url) }
        } else {
            let data = try PropertyListEncoder().encode(Record(project: project, text: text))
            try data.write(to: url, options: [.atomic, .completeFileProtection])
        }
    }
}

struct DraftBox: View {
    @ObservedObject var link: Link
    let edit: () -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var destination: DraftKey?
    @State private var computer = ""
    @State private var entries: [SavedDraft] = []
    @State private var query = ""
    @State private var message = ""
    @State private var replacement: SavedDraft?
    @State private var deleting: SavedDraft?

    private func reload() {
        entries = []
        do { entries = try DraftStore.list(computer); message = "" }
        catch { message = "无法读取草稿，请解锁后重试" }
    }

    private var filtered: [SavedDraft] {
        entries.filter { query.isEmpty || $0.project.localizedStandardContains(query) || $0.text.localizedStandardContains(query) }
    }

    private var canRestore: Bool {
        destination != nil && destination == link.composerDestination && destination?.computer == computer
    }

    private func restore(_ entry: SavedDraft) {
        guard canRestore && entry.computer == computer else { return }
        link.draft = entry.text
        dismiss()
        edit()
    }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    Toggle("自动保存多行草稿", isOn: $link.autosaveDrafts)
                    Picker("电脑", selection: $computer) {
                        Text("选择电脑").tag("")
                        ForEach(link.computers, id: \.pin) { Text($0.title).tag($0.pin) }
                    }
                } footer: {
                    Text(link.autosaveDrafts ? "仅保存在本机。恢复只会填入编辑框。" : "已停止自动保存，原有草稿仍可查看或手动删除。")
                }
                if !message.isEmpty { Text(message).foregroundStyle(.orange) }
                if filtered.isEmpty { Text(query.isEmpty ? "暂无已保存的草稿" : "没有匹配的草稿").foregroundStyle(.secondary) }
                ForEach(filtered) { entry in
                    Section {
                        Text(entry.text).textSelection(.enabled)
                        HStack {
                            Button("复制") {
                                UIPasteboard.general.setItems([["public.utf8-plain-text": entry.text]], options: [.localOnly: true])
                                message = "已复制"
                            }
                            Spacer()
                            Button("恢复到当前终端") {
                                if link.draft.isEmpty || link.draft == entry.text { restore(entry) }
                                else { replacement = entry }
                            }.disabled(!canRestore)
                            Spacer()
                            Button("删除", role: .destructive) { deleting = entry }
                        }.buttonStyle(.borderless)
                    } header: {
                        VStack(alignment: .leading) {
                            Text(entry.project).textCase(nil)
                            Text(entry.modified.formatted(date: .abbreviated, time: .shortened))
                        }
                    }
                }
            }
            .navigationTitle("草稿箱").navigationBarTitleDisplayMode(.inline)
            .searchable(text: $query, prompt: "搜索项目、终端或草稿")
            .toolbar { Button("完成") { dismiss() } }
            .onAppear { destination = link.composerDestination; computer = link.activePin ?? ""; reload() }
            .onChange(of: computer) { _, _ in reload() }
            .alert("替换当前未发送的草稿？", isPresented: Binding(get: { replacement != nil }, set: { if !$0 { replacement = nil } }), presenting: replacement) { entry in
                Button("替换", role: .destructive) { restore(entry) }
                Button("取消", role: .cancel) {}
            }
            .alert("删除这条草稿？", isPresented: Binding(get: { deleting != nil }, set: { if !$0 { deleting = nil } }), presenting: deleting) { entry in
                Button("删除", role: .destructive) {
                    do { try link.deleteDraft(entry); reload() }
                    catch { message = "删除失败，草稿可能已变化，请重新打开草稿箱" }
                }
                Button("取消", role: .cancel) {}
            }
        }
    }
}

struct SavedCommand: Codable, Identifiable {
    var id = UUID()
    var title = ""
    var text = ""
}

extension DraftStore {
    private static func commandURL(_ pin: String) throws -> URL {
        try directory().appendingPathComponent("commands-" + digest(pin))
    }

    static func commands(_ pin: String) throws -> [SavedCommand] {
        let url = try commandURL(pin)
        guard FileManager.default.fileExists(atPath: url.path) else { return [] }
        return try PropertyListDecoder().decode([SavedCommand].self, from: Data(contentsOf: url))
    }

    static func saveCommands(_ entries: [SavedCommand], for pin: String) throws {
        let url = try commandURL(pin)
        if entries.isEmpty {
            if FileManager.default.fileExists(atPath: url.path) { try FileManager.default.removeItem(at: url) }
        } else {
            try PropertyListEncoder().encode(entries).write(to: url, options: [.atomic, .completeFileProtection])
        }
    }
}

struct CommandBox: View {
    @ObservedObject var link: Link
    let edit: () -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var destination: DraftKey?
    @State private var entries: [SavedCommand] = []
    @State private var editing: SavedCommand?
    @State private var replacement: SavedCommand?
    @State private var deleting: SavedCommand?
    @State private var error = ""

    private var available: Bool { destination != nil && destination == link.composerDestination }

    private func save(_ list: [SavedCommand]) {
        guard available, let destination else { error = "当前终端已变化，请重新打开"; return }
        do {
            try DraftStore.saveCommands(list, for: destination.computer)
            entries = list
            editing = nil
            error = ""
        } catch { self.error = "未能保存常用命令，请解锁后重试" }
    }

    private func fill(_ entry: SavedCommand) {
        guard available else { return }
        link.draft = entry.text
        dismiss()
        edit()
    }

    var body: some View {
        NavigationStack {
            List {
                if !error.isEmpty { Text(error).foregroundStyle(.orange) }
                Section {
                    Button("新建命令", systemImage: "plus") { editing = SavedCommand() }
                    if !link.draft.isEmpty {
                        Button("从当前草稿添加", systemImage: "doc.on.doc") { editing = SavedCommand(text: link.draft) }
                    }
                } footer: { Text("仅在本机为这台电脑保存。填入后需手动发送，请勿保存密码。") }
                ForEach(entries) { entry in
                    VStack(alignment: .leading, spacing: 8) {
                        Text(entry.title).font(.headline)
                        Text(entry.text).font(.system(.body, design: .monospaced))
                        HStack {
                            Button("填入编辑框") {
                                if link.draft.isEmpty || link.draft == entry.text { fill(entry) }
                                else { replacement = entry }
                            }
                            Spacer()
                            Button("编辑") { editing = entry }
                            Button("删除", role: .destructive) { deleting = entry }
                        }.buttonStyle(.borderless)
                    }
                }
            }
            .disabled(!available)
            .navigationTitle("常用命令").navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("完成") { dismiss() } }
            .onAppear {
                guard let key = link.composerDestination, key.persistent else { error = "请连接已配对的电脑"; return }
                do { entries = try DraftStore.commands(key.computer); destination = key }
                catch { self.error = "无法读取常用命令，请解锁后重试" }
            }
            .sheet(item: $editing) { entry in
                CommandEditor(entry: entry, error: $error) { changed in
                    var next = entries
                    if let i = next.firstIndex(where: { $0.id == changed.id }) { next[i] = changed }
                    else { next.append(changed) }
                    save(next)
                }
            }
            .alert("替换当前未发送的草稿？", isPresented: Binding(get: { replacement != nil }, set: { if !$0 { replacement = nil } }), presenting: replacement) { entry in
                Button("替换", role: .destructive) { fill(entry) }
                Button("取消", role: .cancel) {}
            }
            .alert("删除这条常用命令？", isPresented: Binding(get: { deleting != nil }, set: { if !$0 { deleting = nil } }), presenting: deleting) { entry in
                Button("删除", role: .destructive) { save(entries.filter { $0.id != entry.id }) }
                Button("取消", role: .cancel) {}
            }
        }
    }
}

private struct CommandEditor: View {
    @State var entry: SavedCommand
    @Binding var error: String
    let save: (SavedCommand) -> Void
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Form {
                TextField("名称", text: $entry.title)
                Section("命令内容") {
                    TextEditor(text: $entry.text).font(.system(.body, design: .monospaced))
                        .autocorrectionDisabled().textInputAutocapitalization(.never).frame(minHeight: 140)
                }
                if !error.isEmpty { Text(error).foregroundStyle(.orange) }
            }
            .navigationTitle("编辑命令").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("保存") { save(entry) }
                        .disabled([entry.title, entry.text].contains { $0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty })
                }
            }
        }
    }
}
