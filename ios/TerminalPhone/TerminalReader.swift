import SwiftUI

/// Freeze the visible snapshot while reading. A terminal can replace lines
/// in place without changing its height or the scroll offset.
struct TerminalReader: View {
    let screen: String
    let cursor: Int?
    let enabled: Bool
    @Binding var typing: Bool
    @Binding var composing: Bool
    let sendText: (String) -> Void
    let sendKey: (String) -> Void
    @State private var caret: CGRect = .zero
    @Binding var size: Double
    let wrap: Bool
    @State private var frozen: String?
    @State private var initialSize: Double?
    @State private var bottom: CGFloat = 0
    @State private var dragging = false
    @Namespace private var viewport

    private struct End: PreferenceKey {
        static var defaultValue: CGFloat = 0
        static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = nextValue() }
    }

    private func follow(_ reader: ScrollViewProxy) {
        if typing && cursor != nil { reader.scrollTo("caret") }
        else { reader.scrollTo("screen", anchor: .bottomLeading) }
    }

    var body: some View {
        GeometryReader { area in
            ScrollViewReader { reader in
                ScrollView(wrap ? .vertical : [.horizontal, .vertical]) {
                    TerminalSurface(screen: frozen ?? screen, cursor: frozen == nil ? cursor : nil,
                                    size: size, wrap: wrap, enabled: enabled && frozen == nil,
                                    typing: $typing, composing: $composing, caret: $caret,
                                    sendText: sendText, sendKey: sendKey)
                        .overlay(alignment: .topLeading) {
                            Color.clear.frame(width: 2, height: caret.height)
                                .offset(x: caret.minX, y: caret.minY).id("caret").allowsHitTesting(false)
                        }
                        .padding(.horizontal, 14).padding(.vertical, 15)
                        .frame(minWidth: area.size.width, minHeight: area.size.height, alignment: .topLeading)
                        .background(GeometryReader { content in
                            Color.clear.preference(key: End.self,
                                value: content.frame(in: .named(viewport)).maxY - area.size.height)
                        })
                        .contentShape(Rectangle())
                        .simultaneousGesture(TapGesture().onEnded {
                            if enabled && frozen == nil { typing = true }
                        })
                        .id("screen")
                }
                .coordinateSpace(name: viewport)
                .defaultScrollAnchor(.bottomLeading)
                .scrollDismissesKeyboard(.interactively)
                .onPreferenceChange(End.self) { distance in
                    bottom = distance
                    if dragging && distance > 10 && frozen == nil { frozen = screen }
                    if distance <= 1 && dragging && initialSize == nil { frozen = nil }
                }
                .simultaneousGesture(DragGesture(minimumDistance: 4)
                    .onChanged { value in
                        dragging = true
                        if value.translation.height > 6 && bottom > 1 && frozen == nil { frozen = screen }
                    }
                    .onEnded { value in
                        dragging = false
                        if value.translation.height < 0 && bottom <= 2 { frozen = nil }
                    })
                .simultaneousGesture(MagnifyGesture()
                    .onChanged { value in
                        if initialSize == nil { initialSize = size }
                        size = min(24, max(10, ((initialSize ?? size) * value.magnification).rounded()))
                    }
                    .onEnded { _ in initialSize = nil })
                .onChange(of: typing) { _, focused in
                    if focused {
                        frozen = nil
                        if cursor != nil { reader.scrollTo("caret") }
                    }
                }
                .onChange(of: caret) { _, _ in
                    if typing && frozen == nil && !dragging && cursor != nil { reader.scrollTo("caret") }
                }
                .onChange(of: screen) { _, _ in
                    if frozen == nil && !dragging { follow(reader) }
                }
                .onChange(of: area.size) { _, _ in
                    if frozen == nil { follow(reader) }
                }
                .onChange(of: size) { _, _ in
                    if frozen == nil { follow(reader) }
                }
                .onChange(of: wrap) { _, _ in
                    if frozen == nil { follow(reader) }
                }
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
