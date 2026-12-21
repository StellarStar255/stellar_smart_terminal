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
