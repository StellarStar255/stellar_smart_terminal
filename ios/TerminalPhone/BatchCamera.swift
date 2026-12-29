@preconcurrency import AVFoundation
import SwiftUI

// Only one capture and one downsample are in flight. Keep the session running
// between shots and never write the camera originals to the user's library.
@MainActor
private final class ShotSession: NSObject, ObservableObject, AVCapturePhotoCaptureDelegate {
    let session = AVCaptureSession()
    private let output = AVCapturePhotoOutput()
    private let queue = DispatchQueue(label: "phone.photo.capture", qos: .userInitiated)
    private var rotation: AVCaptureDevice.RotationCoordinator?
    @Published private(set) var ready = false
    @Published private(set) var working = false
    @Published private(set) var denied = false
    @Published var message = ""
    private var pending: (id: Int64, append: (Data) -> Void)?

    func start() async {
        guard await AVCaptureDevice.requestAccess(for: .video) else {
            denied = true
            message = "请在系统设置中允许相机访问"
            return
        }
        guard !Task.isCancelled else { return }
        denied = false
        message = ""
        guard let device = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back),
              let input = try? AVCaptureDeviceInput(device: device) else {
            message = "相机不可用，请使用相册添加图片"
            return
        }
        rotation = AVCaptureDevice.RotationCoordinator(device: device, previewLayer: nil)
        queue.async { [self, session, output] in
            guard session.canAddInput(input) else { unavailable(); return }
            session.beginConfiguration()
            session.sessionPreset = .photo
            session.addInput(input)
            guard session.canAddOutput(output) else { session.commitConfiguration(); unavailable(); return }
            session.addOutput(output)
            session.commitConfiguration()
            session.startRunning()
            guard session.isRunning else { unavailable(); return }
            DispatchQueue.main.async { self.ready = true }
        }
    }

    nonisolated private func unavailable() {
        DispatchQueue.main.async { self.message = "相机启动失败，请关闭后重试" }
    }

    func stop() {
        pending = nil
        ready = false
        queue.async { [session] in session.stopRunning() }
    }

    func capture(_ append: @escaping (Data) -> Void) {
        guard ready, !working, let rotation else { return }
        working = true
        message = ""
        let settings = AVCapturePhotoSettings()
        pending = (settings.uniqueID, append)
        let angle = rotation.videoRotationAngleForHorizonLevelCapture
        queue.async { [self, session, output] in
            guard session.isRunning, let connection = output.connection(with: .video), connection.isActive else {
                complete(nil, id: settings.uniqueID)
                return
            }
            if connection.isVideoRotationAngleSupported(angle) { connection.videoRotationAngle = angle }
            output.capturePhoto(with: settings, delegate: self)
        }
    }

    nonisolated func photoOutput(_ output: AVCapturePhotoOutput, didFinishProcessingPhoto photo: AVCapturePhoto, error: Error?) {
        let id = photo.resolvedSettings.uniqueID
        guard error == nil, let data = photo.fileDataRepresentation() else { complete(nil, id: id); return }
        Task { complete(try? await PhotoEncoder.encode(data), id: id) }
    }

    nonisolated func photoOutput(_ output: AVCapturePhotoOutput, didFinishCaptureFor settings: AVCaptureResolvedPhotoSettings, error: Error?) {
        if error != nil { complete(nil, id: settings.uniqueID) }
    }

    nonisolated private func complete(_ data: Data?, id: Int64) {
        DispatchQueue.main.async {
            guard let pending = self.pending, pending.id == id else { return }
            self.pending = nil
            self.working = false
            if let data { pending.append(data) }
            else { self.message = "未能保存这张照片，请重拍" }
        }
    }
}

private final class Viewfinder: UIView {
    override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
    var preview: AVCaptureVideoPreviewLayer { layer as! AVCaptureVideoPreviewLayer }
    override func layoutSubviews() {
        super.layoutSubviews()
        guard let connection = preview.connection else { return }
        let angle: CGFloat
        switch window?.windowScene?.interfaceOrientation {
        case .landscapeLeft: angle = 180
        case .landscapeRight: angle = 0
        case .portraitUpsideDown: angle = 270
        default: angle = 90
        }
        if connection.isVideoRotationAngleSupported(angle) { connection.videoRotationAngle = angle }
    }
}

private struct CameraFeed: UIViewRepresentable {
    let session: AVCaptureSession
    func makeUIView(context: Context) -> Viewfinder {
        let view = Viewfinder()
        view.preview.videoGravity = .resizeAspect
        view.preview.session = session
        return view
    }
    func updateUIView(_ view: Viewfinder, context: Context) { view.setNeedsLayout() }
}

struct BatchCamera: View {
    @Binding var photos: [StudioPhoto]
    let limit: Int
    let append: (Data) -> Void
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @Environment(\.scenePhase) private var phase
    @State private var retry = 0
    @StateObject private var camera = ShotSession()

    var body: some View {
        VStack {
            HStack {
                Button("返回") { dismiss() }.disabled(camera.working)
                Spacer()
                Text("已选 \(photos.count) / \(limit)").monospacedDigit()
                Spacer()
                Button("标注", systemImage: "pencil") { dismiss() }.disabled(photos.isEmpty || camera.working)
            }.padding(.horizontal)
            ZStack {
                if camera.ready { CameraFeed(session: camera.session) }
                else if camera.message.isEmpty { ProgressView() }
                if !camera.message.isEmpty {
                    VStack {
                        Text(camera.message)
                        if camera.denied {
                            Button("打开设置") { openURL(URL(string: UIApplication.openSettingsURLString)!) }
                        }
                    }.padding().background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 12))
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
            Button {
                camera.capture { jpeg in
                    append(jpeg)
                    if photos.count >= limit { dismiss() }
                }
            } label: {
                ZStack {
                    Circle().stroke(.white, lineWidth: 3)
                    if camera.working { ProgressView() }
                    else { Circle().fill(.white).padding(5) }
                }.frame(width: 72, height: 72)
            }
            .disabled(!camera.ready || camera.working || photos.count >= limit)
            .accessibilityLabel("拍摄")
            .frame(maxWidth: .infinity)
            .overlay(alignment: .leading) {
                if let last = photos.last {
                    Button { dismiss() } label: { PhotoThumbnail(data: last.jpeg).frame(width: 60, height: 60) }
                        .disabled(camera.working).accessibilityLabel("预览并标注")
                }
            }.padding(.horizontal, 24)
        }
        .padding(.vertical, 8).background(Color.black.ignoresSafeArea()).tint(Ink.amber)
        .task(id: retry) { await camera.start() }
        .onChange(of: phase) { _, phase in
            if phase == .active && camera.denied && AVCaptureDevice.authorizationStatus(for: .video) == .authorized {
                retry += 1
            }
        }
        .onDisappear { camera.stop() }
    }
}
