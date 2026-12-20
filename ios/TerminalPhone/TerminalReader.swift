import SwiftUI

/// Freeze the visible snapshot while reading. A terminal can replace lines
/// in place without changing its height or the scroll offset.
struct TerminalReader: View {
    let screen: String
    let colors: [[Int]]
    let cursor: Int?
    let enabled: Bool
    @Binding var typing: Bool
    @Binding var composing: Bool
    let sendText: (String) -> Void
    let sendKey: (String) -> Void
    @State private var caret: CGRect = .zero
    @Binding var size: Double
    let wrap: Bool
    let swipe: (CGSize) -> Void
    @Binding var frozen: String?
    let restoredAnchor: UnitPoint?
    let inspect: (String, Int) -> Void
    let remember: (UnitPoint) -> Void
    @State private var initialSize: Double?
    @State private var bottom: CGFloat = 0
    @State private var dragging = false
    @State private var followOutput = false
    @Namespace private var viewport

    private struct End: PreferenceKey {
        static var defaultValue = CGRect.zero
        static func reduce(value: inout CGRect, nextValue: () -> CGRect) { value = nextValue() }
    }

    private func follow(_ reader: ScrollViewProxy) {
        guard frozen == nil && !dragging else { return }
        if !typing || (cursor == nil && followOutput) {
            reader.scrollTo("screen", anchor: .bottomLeading)
        } else if cursor != nil && !caret.isEmpty {
            reader.scrollTo("caret")
        }
    }

    var body: some View {
        GeometryReader { area in
            ScrollViewReader { reader in
                ScrollView(wrap ? .vertical : [.horizontal, .vertical]) {
                    TerminalSurface(screen: frozen ?? screen, colors: colors, cursor: frozen == nil ? cursor : nil,
                                    holdCaret: typing && cursor == nil && !followOutput && frozen == nil,
                                    size: size, wrap: wrap, availableWidth: area.size.width - 28,
                                    enabled: enabled && frozen == nil,
                                    typing: $typing, composing: $composing, caret: $caret,
                                    sendText: sendText, sendKey: sendKey, inspect: inspect)
                        .overlay(alignment: .topLeading) {
                            // ScrollViewReader uses the layout frame, before visual offsets.
                            // Include nearby text so the caret isn't pinned to an edge.
                            let above = min(max(0, caret.minY), caret.height * 3, area.size.height / 3)
                            let left = min(max(0, caret.minX), area.size.width / 3)
                            Color.clear
                                .frame(width: left + 12, height: above + caret.height * 2)
                                .id("caret")
                                .padding(.leading, max(0, caret.minX - left))
                                .padding(.top, max(0, caret.minY - above))
                                .allowsHitTesting(false)
                        }
                        .padding(.horizontal, 14).padding(.vertical, 15)
                        .frame(minWidth: area.size.width, minHeight: area.size.height, alignment: .topLeading)
                        .background(GeometryReader { content in
                            Color.clear.preference(key: End.self,
                                value: content.frame(in: .named(viewport)))
                        })
                        .contentShape(Rectangle())
                        .simultaneousGesture(TapGesture(count: 2).exclusively(before: TapGesture()).onEnded { result in
                            switch result {
                            case .first: size = size <= 12 ? 17 : 11
                            case .second: if enabled && frozen == nil { typing = true }
                            }
                        })
                        .id("screen")
                }
                .coordinateSpace(name: viewport)
                .defaultScrollAnchor(typing ? .topLeading : .bottomLeading)
                .scrollDismissesKeyboard(.interactively)
                .task {
                    if let restoredAnchor, frozen != nil {
                        await Task.yield()
                        guard !Task.isCancelled, frozen != nil, !dragging else { return }
                        reader.scrollTo("screen", anchor: restoredAnchor)
                    }
                }
                .onPreferenceChange(End.self) { frame in
                    let distance = frame.maxY - area.size.height
                    bottom = distance
                    if dragging && distance > 10 && frozen == nil { frozen = screen }
                    if distance <= 1 && dragging && initialSize == nil { frozen = nil }
                    if frozen != nil && frame.height > area.size.height {
                        let x = -frame.minX / max(1, frame.width - area.size.width)
                        let y = -frame.minY / (frame.height - area.size.height)
                        remember(UnitPoint(x: min(1, max(0, x)), y: min(1, max(0, y))))
                    }
                }
                .simultaneousGesture(DragGesture(minimumDistance: 4)
                    .onChanged { value in
                        dragging = true
                        if value.translation.height > 6 && bottom > 1 && frozen == nil { frozen = screen }
                    }
                    .onEnded { value in
                        dragging = false
                        if wrap && frozen == nil && initialSize == nil && !typing && !composing {
                            swipe(value.translation)
                        }
                        if value.translation.height < 0 && bottom <= 2 { frozen = nil }
                    })
                .simultaneousGesture(MagnifyGesture()
                    .onChanged { value in
                        if initialSize == nil { initialSize = size }
                        size = min(24, max(10, ((initialSize ?? size) * value.magnification).rounded()))
                    }
                    .onEnded { _ in initialSize = nil })
                // Terminal apps can hide the cursor briefly while repainting.
                // Keep the viewport still unless output has actually taken over.
                .task(id: typing && cursor == nil) {
                    followOutput = false
                    guard typing && cursor == nil else { return }
                    do { try await Task.sleep(for: .milliseconds(650)) } catch { return }
                    guard typing && cursor == nil else { return }
                    followOutput = true
                    follow(reader)
                }
                .onChange(of: typing) { _, focused in
                    if focused { frozen = nil }
                    follow(reader)
                }
                .onChange(of: caret) { previous, current in
                    if typing && cursor != nil && (!wrap || previous.minY != current.minY) {
                        follow(reader)
                    }
                }
                .onChange(of: screen) { _, _ in
                    if !typing || (cursor == nil && followOutput) { follow(reader) }
                }
                .onReceive(NotificationCenter.default.publisher(for: UIResponder.keyboardDidChangeFrameNotification)) { _ in
                    if typing { follow(reader) }
                }
                .onChange(of: area.size) { _, _ in follow(reader) }
                .onChange(of: size) { _, _ in follow(reader) }
                .onChange(of: wrap) { _, _ in follow(reader) }
                .overlay(alignment: .bottomTrailing) {
                    if frozen != nil {
                        Button {
                            frozen = nil
                            follow(reader)
                        } label: {
                            Label("回到最新", systemImage: "arrow.down")
                                .font(.footnote.bold()).padding(12)
                                .background(.regularMaterial, in: Capsule())
                        }.padding(12)
                    }
                }
            }
        }
    }
}
