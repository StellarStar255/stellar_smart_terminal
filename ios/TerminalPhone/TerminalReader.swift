import SwiftUI

/// Freeze the visible snapshot while reading. A terminal can replace lines
/// in place without changing its height or the scroll offset.
struct TerminalReader: View {
    let screen: String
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

    var body: some View {
        GeometryReader { area in
            ScrollViewReader { reader in
                ScrollView(wrap ? .vertical : [.horizontal, .vertical]) {
                    Text(verbatim: frozen ?? screen)
                        .font(.system(size: size, design: .monospaced))
                        .lineSpacing(4)
                        .foregroundStyle(Color(white: 0.92))
                        .fixedSize(horizontal: !wrap, vertical: true)
                        .textSelection(.enabled)
                        .padding(.horizontal, 14).padding(.vertical, 15)
                        .frame(minWidth: area.size.width, minHeight: area.size.height, alignment: .topLeading)
                        .background(GeometryReader { content in
                            Color.clear.preference(key: End.self,
                                value: content.frame(in: .named(viewport)).maxY - area.size.height)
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
                .onChange(of: screen) { _, _ in
                    if frozen == nil && !dragging { reader.scrollTo("screen", anchor: .bottomLeading) }
                }
                .onChange(of: area.size) { _, _ in
                    if frozen == nil { reader.scrollTo("screen", anchor: .bottomLeading) }
                }
                .onChange(of: size) { _, _ in
                    if frozen == nil { reader.scrollTo("screen", anchor: .bottomLeading) }
                }
                .onChange(of: wrap) { _, _ in
                    if frozen == nil { reader.scrollTo("screen", anchor: .bottomLeading) }
                }
                .overlay(alignment: .bottomTrailing) {
                    if frozen != nil {
                        Button {
                            frozen = nil
                            reader.scrollTo("screen", anchor: .bottomLeading)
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
