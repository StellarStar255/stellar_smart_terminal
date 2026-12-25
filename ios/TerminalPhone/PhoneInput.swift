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
        let jpeg = UIImage(cgImage: image).jpegData(compressionQuality: 0.92)
        try Task.checkCancellation()
        guard let jpeg, jpeg.count <= 4 * 1024 * 1024 else { throw CocoaError(.fileReadTooLarge) }
        return jpeg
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
