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
    var unsaved = false
    var uncertain = false
    var stage: String?
}

enum DraftStore {
    struct Record: Codable {
        let project: String
        let text: String
        var uncertain: Bool?
        var stage: String?
        var modified: Date?
    }

    private static func record(_ url: URL) throws -> Record {
        let data = try Data(contentsOf: url)
        if data.starts(with: Data("bplist00".utf8)) {
            return try PropertyListDecoder().decode(Record.self, from: data)
        }
        // Earlier versions wrote UTF-8 text with no terminal metadata.
        guard let text = String(data: data, encoding: .utf8) else { throw CocoaError(.fileReadCorruptFile) }
        return Record(project: "旧版草稿", text: text)
    }

    static func list(_ computer: String) throws -> (entries: [SavedDraft], skipped: Int) {
        let prefix = digest(computer) + "-"
        let urls = try FileManager.default.contentsOfDirectory(at: directory(), includingPropertiesForKeys: [.contentModificationDateKey])
        var entries: [SavedDraft] = []
        var skipped = 0
        for url in urls where url.lastPathComponent.hasPrefix(prefix) {
            try Task.checkCancellation()
            do {
                let saved = try record(url)
                let date = try url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate ?? .distantPast
                entries.append(SavedDraft(id: url.lastPathComponent, computer: computer, project: saved.project,
                                          text: saved.text, modified: date, uncertain: saved.uncertain == true, stage: saved.stage))
            } catch { skipped += 1 }
        }
        return (entries.sorted { $0.modified > $1.modified }, skipped)
    }

    static func delete(_ draft: SavedDraft) throws {
        let url = try directory().appendingPathComponent(draft.id)
        let current = try record(url)
        let modified = try url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate
        guard !draft.unsaved, modified == draft.modified, current.project == draft.project,
              current.text == draft.text, (current.uncertain == true) == draft.uncertain,
              current.stage == draft.stage else { throw CocoaError(.fileWriteFileExists) }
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

    static func clear(_ pin: String, only ids: Set<String>? = nil) throws -> Set<String> {
        var failed = Set<String>()
        let prefix = digest(pin) + "-"
        for file in try FileManager.default.contentsOfDirectory(at: directory(), includingPropertiesForKeys: nil)
            where file.lastPathComponent.hasPrefix(prefix) {
            let id = file.lastPathComponent
            guard ids?.contains(id) != false else { continue }
            do { try FileManager.default.removeItem(at: file) }
            catch { failed.insert(id) }
        }
        return failed
    }

    static func load(_ key: DraftKey) throws -> Record? {
        let url = try file(key)
        guard FileManager.default.fileExists(atPath: url.path) else { return nil }
        var saved = try record(url)
        saved.modified = try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate
        return saved
    }

    static func read(_ key: DraftKey) throws -> String {
        try load(key)?.text ?? ""
    }

    static func write(_ text: String, key: DraftKey, project: String, uncertain: Bool = false, stage: String? = nil) throws {
        let url = try file(key)
        if text.isEmpty {
            if FileManager.default.fileExists(atPath: url.path) { try FileManager.default.removeItem(at: url) }
        } else {
            let data = try PropertyListEncoder().encode(Record(project: project, text: text, uncertain: uncertain ? true : nil, stage: uncertain ? stage : nil))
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
    @State private var skipped = 0
    @State private var query = ""
    @State private var message = ""
    @State private var replacement: Link.DraftReplacement<SavedDraft>?
    @State private var deleting: SavedDraft?

    @State private var reloadID = UUID()
    @State private var loading = false

    private func reload() async {
        let pin = computer
        let request = reloadID
        entries = []
        skipped = 0
        message = ""
        loading = true
        link.flushDraft()
        let worker = Task.detached(priority: .userInitiated) { try DraftStore.list(pin) }
        let result = await withTaskCancellationHandler {
            await worker.result
        } onCancel: { worker.cancel() }
        guard !Task.isCancelled, computer == pin, request == reloadID else { return }
        loading = false
        switch result {
        case .success(let list): (entries, skipped) = list
        case .failure: message = "无法读取草稿，请解锁后重试"
        }
    }

    private var showEmpty: Bool {
        guard filtered.isEmpty, skipped == 0, message.isEmpty else { return false }
        return !link.pastes.keys.contains { $0.computer == computer }
            && !link.batches.keys.contains { $0.computer == computer }
    }

    private var draftRows: some View {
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
                        if let destination, DraftStore.identifier(destination) == entry.id, link.draft.isEmpty || link.draft == entry.text { restore(entry) }
                        else { replacement = link.replacement(for: entry) }
                    }.disabled(!canRestore)
                    Spacer()
                    if !entry.unsaved {
                        Button("删除", role: .destructive) { deleting = entry }
                    }
                }.buttonStyle(.borderless)
                if entry.unsaved {
                    HStack {
                        Button("保存到本机") {
                            do { try link.resolveDraft(entry, save: true); reloadID = UUID() }
                            catch { message = "保存失败，请检查草稿内容和设备存储后重试" }
                        }
                        Spacer()
                        Button("放弃修改", role: .destructive) { deleting = entry }
                    }.buttonStyle(.borderless)
                }
            } header: {
                VStack(alignment: .leading) {
                    if entry.uncertain { Label("发送未确认，重发前请核对", systemImage: "exclamationmark.circle").foregroundStyle(.orange) }
                    if entry.unsaved { Label("尚未保存 · 仅在内存中", systemImage: "exclamationmark.triangle").foregroundStyle(.orange) }
                    Text(entry.project).textCase(nil)
                    Text(entry.modified.formatted(date: .abbreviated, time: .shortened))
                }
            }
        }
    }

    private var deviceOverview: some View {
        DisclosureGroup("各电脑的本机草稿") {
            ForEach(link.orderedComputers, id: \.pin) { peer in
                Button {
                    computer = peer.pin
                    query = ""
                } label: {
                    VStack(alignment: .leading) {
                        Text(link.computerName(peer))
                        TimelineView(.periodic(from: .now, by: 15)) { tick in
                            Text(link.computerStatus(peer, now: tick.date) + " · " + localSummary(peer.pin))
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
            }
        }
        .task(id: reloadID) {
            let pins = link.computers.map(\.pin)
            for pin in pins {
                let result = await Task.detached(priority: .utility) { try? DraftStore.list(pin) }.value
                guard !Task.isCancelled else { return }
                if let result {
                    let count = link.visibleDrafts(result.entries, for: pin).count
                    draftCounts[pin] = "\(count) 条草稿" + (result.skipped > 0 ? " · 部分不可读" : "")
                } else { draftCounts[pin] = "无法读取" }
            }
        }
    }

    @State private var draftCounts: [String: String] = [:]
    private func localSummary(_ pin: String) -> String {
        let texts = link.pastes.keys.filter { $0.computer == pin }.count
        let photos = link.batches.filter { $0.key.computer == pin }.values.reduce(0) { $0 + $1.remaining.count }
        return (draftCounts[pin] ?? "读取中") + " · 暂存 \(texts) 条文字、\(photos) 张图片"
    }

    private var filtered: [SavedDraft] {
        link.visibleDrafts(entries, for: computer).filter { query.isEmpty || $0.project.localizedStandardContains(query) || $0.text.localizedStandardContains(query) }
    }

    private var canRestore: Bool {
        destination != nil && destination == link.composerDestination && destination?.computer == computer
    }

    private func restore(_ entry: SavedDraft) {
        guard canRestore, entry.computer == computer, filtered.contains(where: { $0.id == entry.id && $0.text == entry.text }) else { return }
        link.restoreDraft(entry)
        dismiss()
        edit()
    }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    if link.computers.count > 1 { deviceOverview }
                    Toggle("自动保存多行草稿", isOn: $link.autosaveDrafts)
                    Picker("电脑", selection: $computer) {
                        Text("选择电脑").tag("")
                        ForEach(link.computers, id: \.pin) { Text(link.computerName($0)).tag($0.pin) }
                    }
                } footer: {
                    Text(link.autosaveDrafts ? "仅保存在本机。恢复只会填入编辑框。" : "已停止自动保存，原有草稿仍可查看或手动删除。")
                }
                RecoveryItems(link: link, computer: computer, query: query)
                if skipped > 0 {
                    Text("有 \(skipped) 条草稿暂时无法读取，原文件仍保留。").foregroundStyle(.orange)
                }
                if !message.isEmpty { Text(message).foregroundStyle(.orange) }
                if loading { ProgressView("正在读取草稿…") }
                else if showEmpty { Text(query.isEmpty ? "暂无已保存的草稿" : "没有匹配的草稿").foregroundStyle(.secondary) }
                draftRows
            }
            .navigationTitle("草稿箱").navigationBarTitleDisplayMode(.inline)
            .searchable(text: $query, prompt: "搜索项目、终端或草稿")
            .toolbar { Button("完成") { dismiss() } }
            .onAppear { destination = link.composerDestination; computer = link.activePin ?? "" }
            .task(id: computer + reloadID.uuidString) { await reload() }
            .onChange(of: link.unsavedCount) { old, new in
                if new < old { entries = []; reloadID = UUID() }
            }
            .onChange(of: link.autosaveDrafts) { _, _ in reloadID = UUID() }
            .alert("确认恢复草稿？", isPresented: Binding(get: { replacement != nil }, set: { if !$0 { replacement = nil } }), presenting: replacement) { request in
                Button("恢复到当前终端") {
                    guard link.canReplace(request) else { message = "终端或草稿已变化，请重新选择"; return }
                    restore(request.value)
                }
                Button("取消", role: .cancel) {}
            } message: { request in
                let warning = link.draft.isEmpty ? "" : "\n会替换当前草稿。"
                Text(verbatim: "来源 · \(request.value.project)\n目标 · \(link.destinationLabel)\(warning)\n仅填入编辑框，不会发送。")
            }
            .alert(deleting?.unsaved == true ? "放弃未保存的修改？已保存的版本将保留。" : "删除这条草稿？", isPresented: Binding(get: { deleting != nil }, set: { if !$0 { deleting = nil } }), presenting: deleting) { entry in
                Button(entry.unsaved ? "放弃修改" : "删除", role: .destructive) {
                    guard entry.computer == computer else { return }
                    do {
                        if entry.unsaved { try link.resolveDraft(entry, save: false) }
                        else { try link.deleteDraft(entry) }
                        reloadID = UUID()
                    }
                    catch { message = "操作失败，草稿可能已变化，请重新打开草稿箱" }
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
    var favorite: Bool?
    var template: Bool?

    private static let field = try! NSRegularExpression(pattern: #"\{\{([^{}\r\n]{1,60})\}\}"#)

    private var fields: [(NSRange, String)] {
        guard template == true else { return [] }
        let source = text as NSString
        return Self.field.matches(in: text, range: NSRange(location: 0, length: source.length)).compactMap { match in
            let name = source.substring(with: match.range(at: 1)).trimmingCharacters(in: .whitespaces)
            return name.isEmpty ? nil : (match.range, name)
        }
    }

    var parameters: [String] {
        var seen = Set<String>()
        return fields.map { $0.1 }.filter { seen.insert($0).inserted }
    }

    func rendered(_ values: [String: String]) -> String? {
        let result = NSMutableString(string: text)
        for (range, name) in fields.reversed() {
            guard let value = values[name], !value.isEmpty, !value.contains(where: { $0.isNewline }),
                  value.utf8.count <= 32768, result.length - range.length + value.utf16.count <= 32768 else { return nil }
            result.replaceCharacters(in: range, with: value)
        }
        let output = result as String
        return output.utf8.count <= 32768 ? output : nil
    }

    func matches(_ query: String) -> Bool {
        query.isEmpty || title.localizedStandardContains(query) || text.localizedStandardContains(query)
    }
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
    @State private var query = ""
    @State private var copied: UUID?
    @State private var customizing: SavedCommand?
    @State private var editing: SavedCommand?
    @State private var replacement: Link.DraftReplacement<SavedCommand>?
    @State private var deleting: SavedCommand?
    @State private var confirming: Link.DesktopPreset?
    @State private var replacingPreset: Link.DraftReplacement<Link.DesktopPreset>?
    @Environment(\.scenePhase) private var phase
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

    @ViewBuilder private func commandSection(_ stars: Bool) -> some View {
        let group = entries.filter { ($0.favorite == true) == stars && $0.matches(query) }
        if !group.isEmpty {
            Section(stars ? "收藏" : "命令") {
                ForEach(group) { entry in
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Text(entry.title).font(.headline)
                            Spacer()
                            Button {
                                var next = entries
                                guard let i = next.firstIndex(where: { $0.id == entry.id }) else { return }
                                next[i].favorite = !stars
                                save(next)
                            } label: { Image(systemName: stars ? "star.fill" : "star") }
                            .accessibilityLabel(stars ? "取消收藏" : "收藏")
                        }
                        Text(entry.text).font(.system(.body, design: .monospaced))
                        HStack {
                            Button(entry.template == true ? "填写参数" : "填入编辑框") {
                                if entry.template == true { customizing = entry }
                                else if link.draft.isEmpty || link.draft == entry.text { fill(entry) }
                                else { replacement = link.replacement(for: entry) }
                            }
                            Spacer()
                            Button(copied == entry.id ? "已复制" : "复制") {
                                UIPasteboard.general.setItems([["public.utf8-plain-text": entry.text]], options: [.localOnly: true])
                                copied = entry.id
                            }
                            Button("编辑") { editing = entry }
                            Button("删除", role: .destructive) { deleting = entry }
                        }
                    }.buttonStyle(.borderless).moveDisabled(!query.isEmpty)
                }.onMove { from, to in
                    guard query.isEmpty else { return }
                    var moved = group
                    moved.move(fromOffsets: from, toOffset: to)
                    let other = entries.filter { ($0.favorite == true) != stars }
                    save(stars ? moved + other : other + moved)
                }
            }
        }
    }

    private func matches(_ item: Link.DesktopPreset) -> Bool {
        query.isEmpty || item.title.localizedCaseInsensitiveContains(query) || item.text.localizedCaseInsensitiveContains(query)
    }

    private func fillPreset(_ item: Link.DesktopPreset) {
        guard available, link.currentPreset(item) else { error = "命令或终端已变化，请重新选择"; return }
        fill(SavedCommand(title: item.title, text: item.text))
    }

    @ViewBuilder private func desktopSection(_ catalog: Link.PresetCatalog, project: Bool) -> some View {
        let items = catalog.items.filter { ($0.scope == "project") == project && matches($0) }
        if !items.isEmpty {
            Section(project ? "当前项目 · " + catalog.project : "全局命令") {
                ForEach(items) { item in
                    VStack(alignment: .leading, spacing: 9) {
                        Text(item.title).font(.headline)
                        Text(item.text).font(.body.monospaced()).fixedSize(horizontal: false, vertical: true)
                        HStack {
                            Button("填入编辑框", systemImage: "square.and.pencil") {
                                if link.draft.isEmpty || link.draft == item.text { fillPreset(item) }
                                else { replacingPreset = link.replacement(for: item) }
                            }
                            Spacer()
                            Button("执行", systemImage: "play.fill") { confirming = item }
                                .disabled(!link.presetBlocker.isEmpty)
                                .opacity(link.presetBlocker.isEmpty ? 1 : 0.4)
                        }.buttonStyle(.borderless)
                    }.padding(.vertical, 4)
                }
            }.textCase(nil)
        }
    }

    @ViewBuilder private var desktopCommands: some View {
        if link.presetAccess == nil {
            Text("更新电脑端后可读取项目和全局快捷命令。").foregroundStyle(.secondary)
        } else if link.presetAccess == false {
            Text("请在电脑端「共享与权限」允许输入，并勾选「共享项目和全局快捷命令」。").foregroundStyle(.secondary)
        } else if let catalog = link.presetCatalog, catalog.origin == link.menuContext {
            if !link.presetBlocker.isEmpty {
                Label(link.presetBlocker, systemImage: "info.circle").font(.footnote).foregroundStyle(.secondary)
            }
            desktopSection(catalog, project: true)
            desktopSection(catalog, project: false)
            if catalog.items.isEmpty && query.isEmpty { Text("电脑端暂无快捷命令").foregroundStyle(.secondary) }
            if catalog.omitted > 0 {
                Text("已略过 \(catalog.omitted) 条过长或格式不支持的命令。").font(.footnote)
            }
        } else if !link.presetError.isEmpty {
            Text(link.presetError).foregroundStyle(.orange)
        } else { ProgressView("正在读取电脑端命令") }
    }

    var body: some View {
        NavigationStack {
            List {
                if !error.isEmpty { Text(error).foregroundStyle(.orange) }
                desktopCommands
                if destination?.persistent == true {
                    Section {
                        Button("新建命令", systemImage: "plus") { editing = SavedCommand() }
                        if !link.draft.isEmpty {
                            Button("从当前草稿添加", systemImage: "doc.on.doc") { editing = SavedCommand(text: link.draft) }
                        }
                    } header: { Text("本机常用命令") } footer: { Text("仅在本机为这台电脑保存。填入后需手动发送，请勿保存密码。") }
                    commandSection(true)
                    commandSection(false)
                }
                if !query.isEmpty && !entries.contains(where: { $0.matches(query) })
                    && link.presetCatalog?.items.contains(where: matches) != true {
                    Text("没有匹配的命令").foregroundStyle(.secondary)
                }
            }
            .disabled(!available)
            .navigationTitle("快捷命令").navigationBarTitleDisplayMode(.inline)
            .searchable(text: $query, placement: .navigationBarDrawer(displayMode: .always), prompt: "搜索名称或命令内容")
            .toolbar {
                if entries.count > 1 { ToolbarItem(placement: .topBarLeading) { EditButton().disabled(!query.isEmpty) } }
                ToolbarItem(placement: .topBarTrailing) { Button("关闭") { dismiss() } }
            }
            .onAppear {
                guard let key = link.composerDestination else { dismiss(); return }
                destination = key
                guard key.persistent else { return }
                do { entries = try DraftStore.commands(key.computer) }
                catch { self.error = "无法读取常用命令，请解锁后重试" }
            }
            .task(id: link.presetAccess == true && phase == .active) {
                guard link.presetAccess == true, phase == .active else { link.clearPresets(); return }
                while !Task.isCancelled {
                    link.fetchPresets()
                    do { try await Task.sleep(for: .seconds(5)) } catch { return }
                }
            }
            .onChange(of: link.menuContext) { _, _ in dismiss() }
            .onChange(of: link.control) { _, allowed in if !allowed { dismiss() } }
            .onDisappear { link.clearPresets() }
            .onChange(of: link.presetCatalog) { _, _ in
                if let confirming, !link.currentPreset(confirming) { self.confirming = nil }
                if let replacingPreset, !link.currentPreset(replacingPreset.value) { self.replacingPreset = nil }
            }
            .alert("在当前终端执行？", isPresented: Binding(get: { confirming != nil }, set: { if !$0 { confirming = nil } }), presenting: confirming) { item in
                Button("确认执行") {
                    if link.runPreset(item) { dismiss() }
                    else { error = "终端或命令已变化，未发送，请重新核对" }
                }
                Button("取消", role: .cancel) {}
            } message: { item in
                Text(link.compactSelectedName + "\n" + item.title + "\n\n" + item.text)
            }
            .alert("替换当前未发送的草稿？", isPresented: Binding(get: { replacingPreset != nil }, set: { if !$0 { replacingPreset = nil } }), presenting: replacingPreset) { request in
                Button("替换", role: .destructive) {
                    guard link.canReplace(request) else { error = "终端或草稿已变化，请重新选择"; return }
                    fillPreset(request.value)
                }
                Button("取消", role: .cancel) {}
            }
            .sheet(item: $customizing) { entry in
                CommandParameters(entry: entry, link: link, destination: destination) { text in
                    guard available else { return }
                    link.draft = text
                    customizing = nil
                    dismiss()
                    edit()
                }
            }
            .sheet(item: $editing) { entry in
                CommandEditor(entry: entry, error: $error) { changed in
                    var next = entries
                    if let i = next.firstIndex(where: { $0.id == changed.id }) { next[i] = changed }
                    else { next.append(changed) }
                    save(next)
                }
            }
            .alert("替换当前未发送的草稿？", isPresented: Binding(get: { replacement != nil }, set: { if !$0 { replacement = nil } }), presenting: replacement) { request in
                Button("替换", role: .destructive) {
                    guard link.canReplace(request) else { error = "终端或草稿已变化，请重新选择"; return }
                    fill(request.value)
                }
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
                Toggle("使用参数模板", isOn: Binding(get: { entry.template == true }, set: { entry.template = $0 }))
                if entry.template == true {
                    Text("用 {{参数名}} 标记需要填写的位置，例如 git log -n {{条数}}。同名参数只填一次。")
                        .font(.footnote)
                }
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
                        .disabled((entry.template == true && entry.parameters.isEmpty) || [entry.title, entry.text].contains { $0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty })
                }
            }
        }
    }
}

private struct CommandParameters: View {
    let entry: SavedCommand
    @ObservedObject var link: Link
    let destination: DraftKey?
    let insert: (String) -> Void
    @State private var values: [String: String] = [:]
    @State private var replacing: Link.DraftReplacement<String>?
    @State private var changed = false
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            Form {
                Section("参数") {
                    ForEach(entry.parameters, id: \.self) { name in
                        TextField(name, text: Binding(get: { values[name] ?? "" }, set: { values[name] = $0 }))
                            .textInputAutocapitalization(.never).autocorrectionDisabled()
                    }
                }
                Section("预览 · " + link.destinationLabel) {
                    if let output = entry.rendered(values) {
                        Text(output).font(.system(.body, design: .monospaced)).textSelection(.enabled)
                    } else { Text("请填完全部参数，整条命令不能超过 32 KB。").foregroundStyle(.secondary) }
                    Text("参数按原文插入，空格、引号和其他特殊字符会保留。请核对后再发送。").font(.footnote)
                }
                if changed { Text("终端或草稿已变化，请重新核对").foregroundStyle(.orange) }
                Button("填入编辑框") {
                    guard let output = entry.rendered(values) else { return }
                    if link.draft.isEmpty { insert(output) }
                    else { replacing = link.replacement(for: output) }
                }.disabled(entry.rendered(values) == nil || destination == nil || destination != link.composerDestination)
            }
            .navigationTitle(entry.title).navigationBarTitleDisplayMode(.inline)
            .toolbar { Button("取消") { dismiss() } }
            .alert("替换当前未发送的草稿？", isPresented: Binding(
                get: { replacing != nil }, set: { if !$0 { replacing = nil } }), presenting: replacing) { request in
                Button("替换", role: .destructive) {
                    guard link.canReplace(request) else { changed = true; return }
                    insert(request.value)
                }
                Button("取消", role: .cancel) {}
            }
        }
    }
}

private struct RecoveryItems: View {
    @ObservedObject var link: Link
    let computer: String
    let query: String
    @State private var removal: UUID?
    @State private var copied = false

    var body: some View {
        let texts = link.pastes.filter { $0.key.computer == computer }.map(\.value)
            .filter { query.isEmpty || $0.title.localizedStandardContains(query) || $0.text.localizedStandardContains(query) }
        let photos = link.batches.filter { $0.key.computer == computer }.map(\.value)
            .filter { query.isEmpty || $0.title.localizedStandardContains(query) }
        if link.canUndoRemoval(on: computer) {
            Button("撤销移除暂存", systemImage: "arrow.uturn.backward") { link.undoRemoval(on: computer) }
        }
        if !texts.isEmpty || !photos.isEmpty {
            Section {
                ForEach(texts.sorted { $0.title < $1.title }) { item in
                    VStack(alignment: .leading) {
                        Text(item.title).font(.caption)
                        Text(item.created.formatted(date: .abbreviated, time: .shortened) + " · " +
                             ByteCountFormatter.string(fromByteCount: Int64(item.text.utf8.count), countStyle: .file))
                            .font(.caption2).foregroundStyle(.secondary)
                        Text(item.text).lineLimit(4).textSelection(.enabled)
                        HStack {
                            Button("复制全文") { copy(["public.utf8-plain-text": item.text]) }
                            Spacer()
                            Button("移除", role: .destructive) { removal = item.id }
                        }.buttonStyle(.borderless)
                    }
                }
                ForEach(photos.sorted { $0.title < $1.title }) { batch in
                    VStack(alignment: .leading) {
                        Text(batch.title).font(.caption)
                        Text(batch.created.formatted(date: .abbreviated, time: .shortened) + " · " +
                             ByteCountFormatter.string(fromByteCount: Int64(batch.bytes), countStyle: .file))
                            .font(.caption2).foregroundStyle(.secondary)
                        Text("已确认 \(batch.completed)/\(batch.total) · 点图片复制").font(.footnote)
                        ScrollView(.horizontal) {
                            HStack {
                                ForEach(batch.remaining.indices, id: \.self) { i in
                                    let data = batch.remaining[i]
                                    Button { copy(["public.jpeg": data]) } label: {
                                        PhotoThumbnail(data: data).frame(width: 76, height: 64)
                                    }.buttonStyle(.borderless).accessibilityLabel("复制第 \(batch.completed + i + 1) 张")
                                }
                            }
                        }
                        Button("移除剩余图片", role: .destructive) { removal = batch.id }.buttonStyle(.borderless)
                    }
                }
                if copied { Text("已复制到本机剪贴板").font(.caption) }
            } header: { Text("临时暂存") } footer: {
                Text("仅留在内存中。可在原终端取回或重试，原进程结束后仍可复制。退出 App 后清除。")
            }
            .confirmationDialog("移除这份暂存？", isPresented: Binding(get: { removal != nil }, set: { if !$0 { removal = nil } }),
                                titleVisibility: .visible, presenting: removal) { id in
                Button("移除", role: .destructive) { link.discardRecovery(id) }
            }
        }
    }

    private func copy(_ item: [String: Any]) {
        UIPasteboard.general.setItems([item], options: [.localOnly: true])
        copied = true
    }
}

// Retain UIKit's native editing and undo stack while the destination is unchanged.
struct DraftEditor: View {
    @ObservedObject var link: Link
    let key: DraftKey
    @Environment(\.dismiss) private var dismiss
    @State private var editor = UITextView()

    var body: some View {
        NavigationStack {
            VStack(alignment: .leading) {
                Text(link.destinationLabel).font(.caption).lineLimit(2).padding(.horizontal)
                EditorField(editor: editor, initial: link.draft, conversation: link.conversationInput) { value in
                    if link.composerDestination == key { link.draft = value }
                }
                Text("\(link.draft.utf8.count) / 32768 字节").font(.caption).padding(.horizontal)
            }
            .navigationTitle("编辑草稿").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItemGroup(placement: .topBarLeading) {
                    Button("撤销", systemImage: "arrow.uturn.backward") { editor.undoManager?.undo() }
                    Button("重做", systemImage: "arrow.uturn.forward") { editor.undoManager?.redo() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") {
                        editor.unmarkText()
                        if link.composerDestination == key { link.draft = editor.text; link.flushDraft() }
                        dismiss()
                    }
                }
            }
        }
        .onChange(of: link.composerDestination, initial: true) { _, current in if current != key { dismiss() } }
        .privacySensitive()
    }

    private struct EditorField: UIViewRepresentable {
        let editor: UITextView
        let initial: String
        let conversation: Bool
        let change: (String) -> Void
        final class Delegate: NSObject, UITextViewDelegate {
            var change: (String) -> Void = { _ in }
            func textViewDidChange(_ view: UITextView) {
                // Mirror the visible draft, including unfinished composition, before a
                // disconnect can dismiss this view. Never write it back to the IME.
                change(view.text)
            }
        }
        func makeCoordinator() -> Delegate { Delegate() }
        func makeUIView(context: Context) -> UITextView {
            editor.text = initial
            editor.autocorrectionType = conversation || UserDefaults.standard.bool(forKey: "phone.draftCorrection") ? .default : .no
            editor.autocapitalizationType = .none
            editor.smartDashesType = .no
            editor.smartQuotesType = .no
            editor.font = .preferredFont(forTextStyle: .body)
            editor.adjustsFontForContentSizeCategory = true
            editor.textContainerInset = UIEdgeInsets(top: 12, left: 12, bottom: 12, right: 12)
            editor.delegate = context.coordinator
            DispatchQueue.main.async { editor.becomeFirstResponder() }
            return editor
        }
        func updateUIView(_ view: UITextView, context: Context) { context.coordinator.change = change }
    }
}
