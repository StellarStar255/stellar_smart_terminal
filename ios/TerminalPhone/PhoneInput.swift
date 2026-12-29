import AVFoundation
import Speech
import ImageIO
import UIKit
import SwiftUI

// Decode the preview at display size, without rasterizing a full attachment.
struct PhotoThumbnail: View {
    let data: Data
    @State private var image: UIImage?
    var body: some View {
        Group {
            if let image { Image(uiImage: image).resizable().scaledToFit() }
            else { Image(systemName: "photo") }
        }.task(id: data) {
            image = nil
            let small = await Task.detached(priority: .utility) {
                PhotoEncoder.thumbnail(data, pixels: 228)
            }.value
            if !Task.isCancelled, let small { image = UIImage(cgImage: small) }
        }
    }
}

enum PhotoEncoder {
    static func thumbnail(_ data: Data, pixels: Int) -> CGImage? {
        guard data.count <= 64 * 1024 * 1024,
              let source = CGImageSourceCreateWithData(data as CFData, nil) else { return nil }
        let options: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: pixels
        ]
        return CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary)
    }

    // Keep the caller's cancellation state while running off the main actor.
    // ImageIO and JPEG calls themselves cannot be interrupted mid-call.
    nonisolated static func encode(_ data: Data) async throws -> Data {
        try Task.checkCancellation()
        let image = thumbnail(data, pixels: 2048)
        try Task.checkCancellation()
        guard let image else { throw CocoaError(.fileReadTooLarge) }
        let source = UIImage(cgImage: image)
        for quality: CGFloat in [0.92, 0.8, 0.68] {
            let jpeg = autoreleasepool { source.jpegData(compressionQuality: quality) }
            try Task.checkCancellation()
            if let jpeg, !jpeg.isEmpty, jpeg.count <= 4 * 1024 * 1024 { return jpeg }
        }
        throw CocoaError(.fileReadTooLarge)
    }
}

@MainActor
final class Dictation: ObservableObject {
    @Published private(set) var active = false
    private var generation = UUID()
    private var engine: AVAudioEngine?
    private var recognition: SFSpeechRecognitionTask?
    private var request: SFSpeechAudioBufferRecognitionRequest?

    func start(update: @escaping (String) -> Void, failure: @escaping (String) -> Void) {
        guard !active else { return }
        active = true
        let token = generation
        let locale = Locale.preferredLanguages.first.map { Locale(identifier: $0) } ?? .current
        guard let recognizer = SFSpeechRecognizer(locale: locale), recognizer.supportsOnDeviceRecognition else {
            stop()
            failure("当前语言没有本机语音模型，可使用键盘听写")
            return
        }
        Task { [self] in
            let granted = await AVAudioApplication.requestRecordPermission()
            guard token == generation else { return }
            guard granted else { stop(); failure("请在设置中允许麦克风访问"); return }
            let auth = await withCheckedContinuation { continuation in
                SFSpeechRecognizer.requestAuthorization { continuation.resume(returning: $0) }
            }
            guard token == generation else { return }
            guard auth == .authorized else { stop(); failure("请在设置中允许语音识别"); return }
            do {
                let audio = AVAudioSession.sharedInstance()
                try audio.setCategory(.record, mode: .measurement)
                try audio.setActive(true)
                let engine = AVAudioEngine()
                let node = engine.inputNode
                let format = node.outputFormat(forBus: 0)
                guard format.channelCount > 0, format.sampleRate > 0 else {
                    try? audio.setActive(false, options: .notifyOthersOnDeactivation)
                    stop()
                    failure("麦克风不可用")
                    return
                }
                let request = SFSpeechAudioBufferRecognitionRequest()
                request.requiresOnDeviceRecognition = true
                request.shouldReportPartialResults = true
                request.addsPunctuation = true
                self.request = request
                self.engine = engine
                node.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
                    request.append(buffer)
                }
                recognition = recognizer.recognitionTask(with: request) { [weak self] result, error in
                    let text = result?.bestTranscription.formattedString
                    let finished = result?.isFinal == true
                    Task { @MainActor in
                        guard let self, token == self.generation else { return }
                        if let text { update(text) }
                        if finished || error != nil {
                            self.stop()
                            if error != nil && !finished { failure("听写已停止，已保留识别文字") }
                        }
                    }
                }
                engine.prepare()
                try engine.start()
            } catch {
                stop()
                failure("无法开始听写，请检查麦克风")
            }
        }
    }

    func stop() {
        guard active else { return }
        generation = UUID()
        if let engine {
            engine.stop()
            engine.inputNode.removeTap(onBus: 0)
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
        request?.endAudio()
        recognition?.cancel()
        engine = nil
        request = nil
        recognition = nil
        active = false
    }
}

struct PhotoGallery: Identifiable {
    let id = UUID()
    let title: String
    let images: [Data]
    let start: Int?
}

struct PhotoViewer: View {
    let gallery: PhotoGallery
    @State private var index: Int
    @State private var choosing: Bool
    @Environment(\.dismiss) private var dismiss

    init(_ gallery: PhotoGallery) {
        self.gallery = gallery
        _index = State(initialValue: gallery.start ?? 0)
        _choosing = State(initialValue: gallery.start == nil && gallery.images.count > 1)
    }

    var body: some View {
        VStack(spacing: 8) {
            HStack {
                Text(gallery.title).font(.headline)
                Spacer()
                if !choosing {
                    Text("\(index + 1) / \(gallery.images.count)").monospacedDigit().foregroundStyle(.secondary)
                }
                Button("完成") { dismiss() }.padding(.leading, 10).frame(minHeight: 44)
            }.padding(.horizontal)
            if choosing {
                ScrollView {
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 125))], spacing: 12) {
                        ForEach(gallery.images.indices.reversed(), id: \.self) { i in
                            Button {
                                index = i
                                choosing = false
                            } label: {
                                PhotoThumbnail(data: gallery.images[i]).frame(maxWidth: .infinity)
                                    .frame(height: 140).background(Ink.panel, in: RoundedRectangle(cornerRadius: 10))
                            }.accessibilityLabel("打开第 \(i + 1) 张")
                        }
                    }.padding(.horizontal)
                }
            } else {
                pages
            }
        }.background(Color.black.ignoresSafeArea()).preferredColorScheme(.dark).tint(Ink.amber)
    }

    @ViewBuilder private var pages: some View {
        TabView(selection: $index) {
            ForEach(gallery.images.indices, id: \.self) { i in
                PhotoPage(data: gallery.images[i]).tag(i)
            }
        }.tabViewStyle(.page(indexDisplayMode: .never))
        if gallery.images.count > 1 {
            ScrollViewReader { reader in
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack {
                        ForEach(gallery.images.indices, id: \.self) { i in
                            Button { index = i } label: {
                                PhotoThumbnail(data: gallery.images[i]).frame(width: 56, height: 50)
                                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(i == index ? Ink.amber : .clear, lineWidth: 2))
                            }.id(i).accessibilityLabel("查看第 \(i + 1) 张")
                        }
                    }.padding(4)
                }.onChange(of: index, initial: true) { _, current in reader.scrollTo(current, anchor: .center) }
            }.padding(.horizontal, 8)
        }
    }
}

private struct PhotoPage: View {
    let data: Data
    @State private var image: UIImage?
    @State private var unavailable = false

    var body: some View {
        Group {
            if let image { ZoomPhoto(image: image) }
            else if unavailable { ContentUnavailableView("无法显示图片", systemImage: "photo") }
            else { ProgressView() }
        }.task {
            let decoded = await Task.detached(priority: .userInitiated) {
                PhotoEncoder.thumbnail(data, pixels: 2048)
            }.value
            guard !Task.isCancelled else { return }
            image = decoded.map { UIImage(cgImage: $0) }
            unavailable = decoded == nil
        }.onDisappear { image = nil }
    }
}

private struct ZoomPhoto: UIViewRepresentable {
    let image: UIImage
    final class Canvas: UIScrollView, UIScrollViewDelegate {
        let picture = UIImageView()
        private var lastSize = CGSize.zero
        init(image: UIImage) {
            super.init(frame: .zero)
            picture.image = image
            picture.contentMode = .scaleAspectFit
            picture.accessibilityLabel = "图片大图"
            picture.isAccessibilityElement = true
            addSubview(picture)
            delegate = self
            maximumZoomScale = 6
            showsHorizontalScrollIndicator = false
            showsVerticalScrollIndicator = false
            contentInsetAdjustmentBehavior = .never
            let tap = UITapGestureRecognizer(target: self, action: #selector(toggleZoom))
            tap.numberOfTapsRequired = 2
            addGestureRecognizer(tap)
        }
        required init?(coder: NSCoder) { fatalError() }
        override func layoutSubviews() {
            super.layoutSubviews()
            guard bounds.size != lastSize else { return }
            lastSize = bounds.size
            setZoomScale(1, animated: false)
            picture.frame = CGRect(origin: .zero, size: lastSize)
            contentSize = lastSize
        }
        func viewForZooming(in scrollView: UIScrollView) -> UIView? { picture }
        @objc private func toggleZoom(_ tap: UITapGestureRecognizer) {
            if zoomScale > 1 { setZoomScale(1, animated: true); return }
            let point = tap.location(in: picture)
            let w = bounds.width / 2.5, h = bounds.height / 2.5
            zoom(to: CGRect(x: point.x - w/2, y: point.y - h/2, width: w, height: h), animated: true)
        }
    }
    func makeUIView(context: Context) -> Canvas { Canvas(image: image) }
    func updateUIView(_ view: Canvas, context: Context) {}
}

// Keep the native SwiftUI button for VoiceOver. A single touch owns the
// complete gesture, even as it crosses other keys on the way to the cursor.
struct CursorKeyTouch: UIViewRepresentable {
    let key: ShortcutKey
    let origin: Link.MenuContext
    let send: (ShortcutKey, Bool) -> Bool
    @Environment(\.isEnabled) private var enabled

    func makeUIView(context: Context) -> Pad { Pad() }
    func updateUIView(_ view: Pad, context: Context) {
        if !enabled || origin != view.origin || key != view.key { view.stop() }
        view.origin = origin
        view.key = key
        view.send = send
        view.isUserInteractionEnabled = enabled
    }
    static func dismantleUIView(_ view: Pad, coordinator: ()) { view.stop() }

    final class Pad: UIView {
        var key: ShortcutKey = .left
        var origin: Link.MenuContext?
        var send: (ShortcutKey, Bool) -> Bool = { _, _ in false }
        private let tick = UISelectionFeedbackGenerator()
        private var start: CGPoint?
        private var anchor: CGFloat = 0
        private var sliding = false
        private var repeated = false
        private var repeatTask: Task<Void, Never>?
        private var repeatable: Bool { key == .left || key == .right || key == .backspace }

        func stop() {
            repeatTask?.cancel()
            repeatTask = nil
            start = nil
            backgroundColor = .clear
        }

        override func didMoveToWindow() {
            super.didMoveToWindow()
            if window == nil { stop() }
        }

        override func touchesBegan(_ touches: Set<UITouch>, with event: UIEvent?) {
            guard let point = touches.first?.location(in: self) else { return }
            stop()
            start = point
            anchor = point.x
            sliding = false
            repeated = false
            layer.cornerRadius = 8
            backgroundColor = UIColor.systemOrange.withAlphaComponent(0.32)
            tick.prepare()
            guard repeatable else { return }
            repeatTask = Task { [weak self] in
                do {
                    try await Task.sleep(for: .milliseconds(420))
                    while !Task.isCancelled {
                        guard let self, self.start != nil, !self.sliding else { return }
                        self.repeated = true
                        if self.send(self.key, true) { self.tick.selectionChanged() }
                        try await Task.sleep(for: .milliseconds(self.key == .backspace ? 120 : 85))
                    }
                } catch { return }
            }
        }

        override func touchesMoved(_ touches: Set<UITouch>, with event: UIEvent?) {
            guard let start, let point = touches.first?.location(in: self) else { return }
            let dx = point.x - start.x
            if abs(point.y - start.y) > 30 || (key == .backspace && abs(dx) > 12) {
                stop()
                return
            }
            guard key != .backspace, sliding || abs(dx) >= 9 else { return }
            sliding = true
            repeatTask?.cancel()
            let delta = point.x - anchor
            // Slow strokes resolve individual characters. Fast strokes need
            // less travel per character, with no momentum after lift-off.
            let stride: CGFloat = abs(delta) >= 18 ? 6 : 9
            for _ in 0..<min(3, Int(abs(delta) / stride)) {
                guard send(delta < 0 ? .left : .right, true) else {
                    anchor = point.x
                    break
                }
                anchor += delta < 0 ? -stride : stride
                tick.selectionChanged()
            }
        }

        override func touchesEnded(_ touches: Set<UITouch>, with event: UIEvent?) {
            defer { stop() }
            guard start != nil, !sliding, !repeated, let point = touches.first?.location(in: self),
                  bounds.insetBy(dx: -4, dy: -4).contains(point) else { return }
            if send(key, false) { tick.selectionChanged() }
        }

        override func touchesCancelled(_ touches: Set<UITouch>, with event: UIEvent?) { stop() }
    }
}
