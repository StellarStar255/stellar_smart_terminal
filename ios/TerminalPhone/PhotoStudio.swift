import AVFoundation
import PhotosUI
import SwiftUI

// Geometry is relative to the upright image, independent of the phone's orientation.
struct PhotoMark {
    enum Tool: String, CaseIterable {
        case box = "矩形", line = "直线", arrow = "箭头"
        var symbol: String {
            switch self {
            case .box: "rectangle"
            case .line: "line.diagonal"
            case .arrow: "arrow.up.right"
            }
        }
    }
    enum Tint: String, CaseIterable {
        case red = "红色", amber = "黄色", green = "绿色", blue = "蓝色", white = "白色", black = "黑色"
        var color: UIColor {
            switch self {
            case .red: .systemRed
            case .amber: .systemYellow
            case .green: .systemGreen
            case .blue: .systemBlue
            case .white: .white
            case .black: .black
            }
        }
    }
    let tool: Tool
    let tint: Tint
    let thickness: CGFloat
    let start, end: CGPoint

    func draw(_ context: CGContext, size: CGSize) {
        let a = CGPoint(x: start.x * size.width, y: start.y * size.height)
        let b = CGPoint(x: end.x * size.width, y: end.y * size.height)
        let width = thickness * max(size.width, size.height)
        context.saveGState()
        defer { context.restoreGState() }
        context.setLineWidth(width)
        context.setStrokeColor(tint.color.cgColor)
        context.setLineJoin(.round)
        context.setLineCap(.round)
        if tool == .box {
            context.addRect(CGRect(x: min(a.x,b.x), y: min(a.y,b.y), width: abs(b.x-a.x), height: abs(b.y-a.y)))
        } else {
            context.move(to: a)
            context.addLine(to: b)
            if tool == .arrow {
                let angle = atan2(b.y - a.y, b.x - a.x)
                let head = min(hypot(b.x - a.x, b.y - a.y) * 0.55, width * 5)
                for side in [-0.48, 0.48] as [CGFloat] {
                    context.move(to: b)
                    context.addLine(to: CGPoint(x: b.x - head * cos(angle + side), y: b.y - head * sin(angle + side)))
                }
            }
        }
        context.strokePath()
    }
}

struct StudioPhoto: Identifiable {
    let id = UUID()
    let jpeg: Data
    var marks = [PhotoMark]()
    var redo = [PhotoMark]()

    mutating func append(_ mark: PhotoMark) {
        marks.append(mark)
        redo.removeAll()
    }

    mutating func undoLast() {
        if let mark = marks.popLast() { redo.append(mark) }
    }

    mutating func redoLast() {
        if let mark = redo.popLast() { marks.append(mark) }
    }

    // Keep the original compressed bytes for unedited images. Only rasterize
    // one marked image at a time, at its own resolution, never at screen scale.
    nonisolated func export() throws -> Data {
        guard !marks.isEmpty else { return jpeg }
        guard let image = UIImage(data: jpeg) else { throw CocoaError(.fileReadCorruptFile) }
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        format.opaque = true
        let renderer = UIGraphicsImageRenderer(size: image.size, format: format)
        for quality: CGFloat in [0.92, 0.8, 0.68] {
            let data = renderer.jpegData(withCompressionQuality: quality) { output in
                image.draw(at: .zero)
                for mark in marks { mark.draw(output.cgContext, size: image.size) }
            }
            if !data.isEmpty, data.count <= 4 * 1024 * 1024 { return data }
        }
        throw CocoaError(.fileWriteOutOfSpace)
    }

    nonisolated static func prepare(_ items: [StudioPhoto]) async throws -> [Data] {
        try items.map { item in
            try Task.checkCancellation()
            return try autoreleasepool { try item.export() }
        }
    }
}

private struct MarkupBoard: View {
    let photo: StudioPhoto
    let commit: (PhotoMark) -> Void
    @State private var image: UIImage?
    let tool: PhotoMark.Tool
    let tint: PhotoMark.Tint
    let thickness: CGFloat
    @GestureState private var stroke: PhotoMark?

    private func mark(_ drag: DragGesture.Value, size: CGSize) -> PhotoMark {
        func point(_ p: CGPoint) -> CGPoint {
            CGPoint(x: min(1, max(0, p.x / max(1, size.width))), y: min(1, max(0, p.y / max(1, size.height))))
        }
        return PhotoMark(tool: tool, tint: tint, thickness: thickness,
                         start: point(drag.startLocation), end: point(drag.location))
    }

    var body: some View {
        if let image {
            Image(uiImage: image).resizable().scaledToFit()
                .overlay {
                    GeometryReader { geometry in
                        Canvas { context, size in
                            context.withCGContext { cg in
                                for mark in photo.marks { mark.draw(cg, size: size) }
                                stroke?.draw(cg, size: size)
                            }
                        }
                        .contentShape(Rectangle())
                        .gesture(DragGesture(minimumDistance: 3)
                            .updating($stroke) { drag, value, _ in value = mark(drag, size: geometry.size) }
                            .onEnded { drag in commit(mark(drag, size: geometry.size)) })
                    }
                }
                .clipped().accessibilityLabel("图片标注区域")
        } else {
            ProgressView().onAppear { image = UIImage(data: photo.jpeg) }
        }
    }
}

struct PhotoStudio: View {
    struct Request: Identifiable {
        let id = UUID()
        let origin: Link.ComposerContext
        let camera: Bool
        let destination: String

        // A new tap may renew the menu epoch. Across sockets require a stable,
        // authenticated session, even if the pane ID has been reused.
        func matches(_ current: Link.ComposerContext) -> Bool {
            let old = origin.menu, new = current.menu
            guard current.key == origin.key, old.target == new.target,
                  old.pin == new.pin, old.session == new.session else { return false }
            return old.connection == new.connection ||
                (origin.key.persistent && old.pin?.isEmpty == false && old.session?.isEmpty == false)
        }
    }

    let request: Request
    @ObservedObject var link: Link
    @Environment(\.dismiss) private var dismiss
    @Environment(\.verticalSizeClass) private var height
    @State private var items = [StudioPhoto]()
    @State private var selected = 0
    @State private var tool = PhotoMark.Tool.box
    @State private var tint = PhotoMark.Tint.red
    @State private var thickness: CGFloat = 0.006
    @State private var camera = false
    @State private var picker = false
    @State private var started = false
    @State private var selection = [PhotosPickerItem]()
    @State private var failure = ""
    @State private var discard = false
    @State private var removing = false
    @State private var exportOrigin: Link.ComposerContext?
    @State private var awaitingInput = false
    private var exporting: Bool { exportOrigin != nil || awaitingInput }
    @State private var importing = false
    private let limit = 6

    private var destination: Link.ComposerContext? {
        guard let current = link.composerContext, request.matches(current),
              link.acceptsPhotos, link.retryPhoto == nil, !link.inputBlocked, link.frozen == nil else { return nil }
        return current
    }

    private func inputFailed() {
        awaitingInput = false
        failure = link.error.isEmpty ? "未获得输入权限，请核对终端后重试" : link.error
    }

    private func append(_ jpeg: Data) {
        guard items.count < limit else { return }
        selected = items.count
        items.append(StudioPhoto(jpeg: jpeg))
    }

    private var header: some View {
        HStack {
            Button("取消") { if items.isEmpty { dismiss() } else { discard = true } }
            VStack(spacing: 2) {
                Text("图片标注").font(.headline)
                Text(request.destination).font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
            }.frame(maxWidth: .infinity)
            Button("发送 (\(items.count))") { exportOrigin = destination }
                .buttonStyle(.borderedProminent).tint(Ink.amber).foregroundStyle(.black)
                .disabled(items.isEmpty || destination == nil || importing)
        }.padding(.horizontal, 12)
    }

    private var thumbnails: some View {
        ScrollViewReader { proxy in
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                        Button { selected = index } label: {
                            PhotoThumbnail(data: item.jpeg).frame(width: 52, height: 48)
                                .background(.white.opacity(0.08), in: RoundedRectangle(cornerRadius: 6))
                                .overlay { RoundedRectangle(cornerRadius: 6).stroke(selected == index ? Ink.amber : .clear, lineWidth: 2) }
                                .overlay(alignment: .bottomTrailing) {
                                    if !item.marks.isEmpty { Image(systemName: "pencil.circle.fill").foregroundStyle(.black, Ink.amber) }
                                }
                        }.accessibilityLabel("第 \(index + 1) 张图片").id(item.id)
                    }
                }.padding(3)
            }.onChange(of: selected) { _, index in
                if items.indices.contains(index) { proxy.scrollTo(items[index].id) }
            }
        }.frame(height: 54)
    }

    private var tools: some View {
        VStack(spacing: 4) {
            HStack(spacing: 0) {
                ForEach(PhotoMark.Tool.allCases, id: \.self) { mode in
                    Button { tool = mode } label: {
                        Image(systemName: mode.symbol).frame(width: 44, height: 44)
                            .background(tool == mode ? Ink.amber.opacity(0.2) : .clear, in: RoundedRectangle(cornerRadius: 9))
                            .foregroundStyle(tool == mode ? Ink.amber : .white)
                    }.accessibilityLabel(mode.rawValue)
                }
                Spacer()
                Button { items[selected].undoLast() } label: { Image(systemName: "arrow.uturn.backward").frame(width: 44, height: 44) }
                    .disabled(items[selected].marks.isEmpty).accessibilityLabel("撤销")
                Button { items[selected].redoLast() } label: { Image(systemName: "arrow.uturn.forward").frame(width: 44, height: 44) }
                    .disabled(items[selected].redo.isEmpty).accessibilityLabel("重做")
                Button(role: .destructive) { removing = true } label: { Image(systemName: "trash").frame(width: 44, height: 44) }
                    .accessibilityLabel("删除当前图片")
            }
            HStack(spacing: 0) {
                ForEach(PhotoMark.Tint.allCases, id: \.self) { color in
                    Button { tint = color } label: {
                        Circle().fill(Color(uiColor: color.color)).frame(width: 22, height: 22)
                            .overlay { Circle().stroke(.gray, lineWidth: 1) }
                            .overlay { Circle().stroke(tint == color ? .white : .clear, lineWidth: 2).padding(-4) }
                            .frame(maxWidth: .infinity, minHeight: 42)
                    }.accessibilityLabel(color.rawValue)
                }
                Menu {
                    Picker("线宽", selection: $thickness) {
                        Text("细").tag(CGFloat(0.003))
                        Text("中").tag(CGFloat(0.006))
                        Text("粗").tag(CGFloat(0.012))
                    }
                } label: {
                    Capsule().fill(.white).frame(width: 28, height: thickness * 650).frame(width: 48, height: 44)
                }.accessibilityLabel("线宽")
            }
        }
    }

    private var controls: some View {
        VStack(spacing: 6) {
            if !items.isEmpty { thumbnails; tools }
            HStack {
                Button("拍照", systemImage: "camera") { camera = true }
                Button("相册", systemImage: "photo.on.rectangle") { picker = true }
                Spacer()
                Text("\(items.count) / \(limit)").font(.caption).foregroundStyle(.secondary)
            }.disabled(items.count == limit).buttonStyle(.bordered)
        }.padding(.horizontal, 12)
    }

    @ViewBuilder private var board: some View {
        if items.indices.contains(selected) {
            let item = items[selected]
            MarkupBoard(photo: item, commit: { mark in
                if let index = items.firstIndex(where: { $0.id == item.id }) { items[index].append(mark) }
            }, tool: tool, tint: tint, thickness: thickness)
                .id(items[selected].id).frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            ContentUnavailableView("添加图片", systemImage: "photo.badge.plus", description: Text("拍照或从相册选择，标注后再发送"))
        }
    }

    var body: some View {
        VStack(spacing: 6) {
            header
            if destination == nil && !exporting { Text("原终端或权限已变化，暂时无法发送").font(.caption).foregroundStyle(Ink.amber) }
            if height == .compact {
                HStack { board; controls.frame(width: 300) }
            } else {
                board
                controls
            }
        }
        .disabled(importing || exporting)
        .padding(.vertical, 6).background(Color.black.ignoresSafeArea())
        .preferredColorScheme(.dark).tint(Ink.amber)
        .overlay {
            if importing || exporting {
                VStack {
                    ProgressView(awaitingInput ? "正在获取输入权限…" : exporting ? "正在合成标注…" : "正在读取图片…")
                    if importing {
                        Button("取消读取") { selection = []; importing = false }
                    }
                }.padding().background(.regularMaterial, in: RoundedRectangle(cornerRadius: 14))
            }
        }
        .onAppear {
            guard !started else { return }
            started = true
            if request.camera { camera = true } else { picker = true }
        }
        .fullScreenCover(isPresented: $camera) {
            BatchCamera(photos: $items, limit: limit, append: append)
        }
        .photosPicker(isPresented: $picker, selection: $selection, maxSelectionCount: max(1, limit - items.count),
                      selectionBehavior: .ordered, matching: .images)
        .task(id: picker ? [] : selection) {
            guard !picker, !selection.isEmpty else { return }
            importing = true
            defer { if !Task.isCancelled { importing = false; selection = [] } }
            do {
                var prepared = [Data]()
                for item in selection {
                    guard let data = try await item.loadTransferable(type: Data.self) else { throw CocoaError(.fileReadCorruptFile) }
                    try Task.checkCancellation()
                    prepared.append(try await PhotoEncoder.encode(data))
                }
                try Task.checkCancellation()
                prepared.forEach(append)
            } catch { if !Task.isCancelled { failure = "读取图片失败，请重新选择" } }
        }
        .onChange(of: link.sending) { _, sending in
            if awaitingInput && !sending { inputFailed() }
        }
        .task(id: exportOrigin) {
            guard let origin = exportOrigin else { return }
            defer { exportOrigin = nil }
            do {
                let images = try await StudioPhoto.prepare(items)
                guard !Task.isCancelled else { return }
                guard destination == origin else { failure = "终端状态已变化，请核对后重新发送"; return }
                awaitingInput = true
                link.pasteSelection(images, from: origin) {
                    awaitingInput = false
                    dismiss()
                }
                if awaitingInput && !link.sending { inputFailed() }
            } catch { if !Task.isCancelled { failure = "无法生成图片，请减少标注或更换图片" } }
        }
        .confirmationDialog("放弃本次图片和标注？", isPresented: $discard, titleVisibility: .visible) {
            Button("放弃", role: .destructive) { dismiss() }
        }
        .confirmationDialog("删除当前图片？", isPresented: $removing, titleVisibility: .visible) {
            Button("删除", role: .destructive) {
                items.remove(at: selected)
                selected = min(selected, max(0, items.count - 1))
            }
        }
        .alert("图片处理失败", isPresented: Binding(get: { !failure.isEmpty }, set: { if !$0 { failure = "" } })) {
            Button("好") { failure = "" }
        } message: { Text(failure) }
    }
}
