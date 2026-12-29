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
    @State private var regions = TerminalSurface.Regions()
    @State private var caret: CGRect = .zero
    @Binding var size: Double
    let wrap: Bool
    let swipe: (CGSize) -> Void
    @Binding var frozen: String?
    let restoredAnchor: UnitPoint?
    let inspect: (String, Int) -> Void
    let remember: (UnitPoint) -> Void
    var historyLink: Link? = nil
    var historyBlocked = false
    var openPhotos: ((UUID?) -> Void)?
    var openConversation: (() -> Void)?
    // Gestures need exact offsets, but only crossing the history threshold
    // changes what SwiftUI displays. Keep per-frame samples out of view state.
    private final class Viewport {
        var top: CGFloat = 0
        var bottom: CGFloat = 0
        var horizontal: CGFloat = 0
        var dragging = false
        var translation = CGSize.zero
        var travel: CGFloat = 0
        var lastWheelUp: Bool?

        func resetDrag() {
            dragging = false
            translation = .zero
            travel = 0
            lastWheelUp = nil
        }
        var pending: (revision: UUID?, extent: CGFloat, horizontal: CGFloat)?
    }

    private struct LayoutSample: Equatable {
        let frame: CGRect
        let revision: UUID?
    }
    @GestureState private var touching = false
    @State private var viewport = Viewport()
    @State private var atTop = true
    @State private var historyHint = false
    @State private var initialSize: Double?
    @State private var followOutput = false

    private func moved(_ frame: CGRect, width: CGFloat, height: CGFloat) {
        let distance = frame.maxY - height
        viewport.top = frame.minY
        let nearTop = frame.minY >= -4
        if nearTop != atTop { atTop = nearTop }
        if !wrap {
            viewport.horizontal = min(1, max(0, -frame.minX / max(1, frame.width - width)))
        }
        viewport.bottom = distance
        if viewport.dragging && distance > 10 && frozen == nil && frame.height > height + 1 { frozen = screen }
        if distance <= 1 && viewport.dragging && frozen != nil && initialSize == nil &&
            historyLink?.inlineHistory != true { frozen = nil }
        if frozen != nil && page == nil && frame.height > height {
            let x = -frame.minX / max(1, frame.width - width)
            let y = -frame.minY / (frame.height - height)
            remember(UnitPoint(x: min(1, max(0, x)), y: min(1, max(0, y))))
        }
    }

    private func follow(_ reader: ScrollViewProxy) {
        guard frozen == nil && !viewport.dragging else { return }
        if !typing || (cursor == nil && followOutput) {
            reader.scrollTo("screen", anchor: .bottomLeading)
        } else if cursor != nil && !caret.isEmpty {
            reader.scrollTo("caret")
        }
    }

    private var page: Link.History? {
        guard frozen != nil, let link = historyLink, link.inlineHistory, link.canReadHistory else { return nil }
        return link.history
    }

    private var replayText: String? {
        guard let link = historyLink, link.replay.indices.contains(link.replayIndex) else { return nil }
        return link.replay[link.replayIndex]
    }

    private var usesWheel: Bool {
        historyLink?.canScrollApplication == true && page == nil && replayText == nil
    }

    private func endDrag() {
        viewport.resetDrag()
        historyLink?.cancelDragWheel()
    }

    private func trackEdge(_ translation: CGSize) {
        // Like Android, count only movement at the edge. Local panning
        // should neither send a wheel event nor delay a reversal.
        let dy = translation.height - viewport.translation.height
        let dx = translation.width - viewport.translation.width
        viewport.translation = translation
        guard dy != 0 || dx != 0 else { return }
        let up = dy > 0
        guard let link = historyLink, usesWheel, !historyBlocked, !composing,
              initialSize == nil, abs(dy) > abs(dx),
              up ? viewport.top >= -1 : (viewport.bottom <= 1 && link.remoteScrolling) else {
            viewport.travel = 0
            viewport.lastWheelUp = nil
            historyLink?.cancelDragWheel()
            return
        }
        if viewport.travel * dy < 0 || viewport.lastWheelUp != up {
            link.cancelDragWheel()
            if viewport.travel * dy < 0 { viewport.travel = 0 }
        }
        viewport.travel += dy
        guard abs(viewport.travel) >= (viewport.lastWheelUp == up ? 64 : 26) else { return }
        viewport.lastWheelUp = up
        viewport.travel = 0
        if up { typing = false }
        link.dragWheel(up: up)
    }

    private func earlier() {
        guard !historyBlocked, !composing, let link = historyLink else { return }
        if !link.canScrollApplication { historyHint = true }
        guard link.canReadHistory else { return }
        typing = false
        guard !link.loadingHistory || link.remoteScrolling else { return }
        if !link.canScrollApplication && !link.loadingHistory {
            viewport.pending = (page?.revision, max(0, viewport.bottom - viewport.top), viewport.horizontal)
        }
        link.readEarlier()
    }

    @ViewBuilder private var historyStatus: some View {
        if let link = historyLink, historyHint || link.inlineHistory,
           atTop || link.loadingHistory || !link.historyError.isEmpty || !link.canReadHistory {
            Group {
                if !link.canReadHistory {
                    Text("请在电脑「共享与权限」中开启「允许读取回滚历史」")
                } else if link.remoteScrolling {
                    if !link.historyError.isEmpty { Text(link.historyError) }
                } else if !link.replay.isEmpty {
                    if historyHint && link.replay.count == 1 { Text("暂无更早内容") }
                } else if link.loadingHistory {
                    Label("正在加载历史…", systemImage: "clock")
                } else if !link.historyError.isEmpty {
                    Button(link.historyError + " · 重新加载", action: earlier)
                } else if historyHint, let page, page.before.isEmpty {
                    Text(page.limited ? "已达历史阅读上限" : "已到历史开头")
                }
            }
            .font(.footnote).padding(8).background(.regularMaterial, in: Capsule()).padding(4)
        }
    }

    var body: some View {
        GeometryReader { area in
            ScrollViewReader { reader in
                let revision = page?.revision
                let origin = historyLink?.menuContext
                let scope = historyLink?.mouseScope
                ScrollView(wrap ? .vertical : [.horizontal, .vertical]) {
                    TerminalSurface(screen: historyLink?.remoteScrolling == true ? screen : (replayText ?? page?.text ?? frozen ?? screen),
                                    colors: historyLink?.remoteScrolling == true ? (historyLink?.colors ?? []) : (replayText == nil && page == nil ? colors : []), cursor: frozen == nil ? cursor : nil,
                                    holdCaret: typing && cursor == nil && !followOutput && frozen == nil,
                                    size: size, wrap: wrap, availableWidth: area.size.width - 28,
                                    enabled: enabled && frozen == nil,
                                    typing: $typing, composing: $composing, caret: $caret,
                                    sendText: sendText, sendKey: sendKey, inspect: inspect, regions: regions,
                                    photos: frozen == nil && replayText == nil && historyLink?.remoteScrolling != true
                                        ? historyLink?.inlinePhotos ?? [] : [],
                                    paused: frozen != nil && page == nil && replayText == nil && historyLink?.remoteScrolling != true)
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
                        .padding(.top, page == nil ? 0 : 44)
                        .frame(minWidth: area.size.width, minHeight: area.size.height, alignment: .topLeading)
                        .onGeometryChange(for: LayoutSample.self) { content in
                            LayoutSample(frame: content.frame(in: .scrollView), revision: revision)
                        } action: { sample in
                            moved(sample.frame, width: area.size.width, height: area.size.height)
                            // Keep the scroll view alive across prepends. Anchor once the
                            // new page has a measured height, without a fixed delay.
                            guard let revision = sample.revision, let pending = viewport.pending,
                                  revision != pending.revision else { return }
                            viewport.pending = nil
                            let extent = sample.frame.height - area.size.height
                            guard extent > 0, !viewport.dragging else { return }
                            let reveal = min(area.size.height / 3, size * 6)
                            let y = max(0, 1 - (pending.extent + reveal) / extent)
                            let anchor = UnitPoint(x: wrap ? 0 : pending.horizontal, y: y)
                            DispatchQueue.main.async {
                                guard !viewport.dragging, page?.revision == revision else { return }
                                reader.scrollTo("screen", anchor: anchor)
                            }
                        }
                        .contentShape(Rectangle())
                        .simultaneousGesture(TapGesture(count: 2).exclusively(before: SpatialTapGesture(coordinateSpace: .global)).onEnded { result in
                            switch result {
                            case .first: size = size <= 12 ? 17 : 11
                            case .second(let tap):
                                if let openPhotos, !composing, let surface = regions.surface {
                                    let point = surface.convert(tap.location, from: nil)
                                    if let id = surface.previewID(at: point) { openPhotos(id); return }
                                    if surface.hitsPhoto(at: point) { openPhotos(nil); return }
                                }
                                if enabled, typing, !composing, !historyBlocked, frozen == nil,
                                   replayText == nil, page == nil, let cursor,
                                   let link = historyLink, link.canUseMenuKey, !link.remoteScrolling,
                                   link.screen == screen, link.cursor == cursor,
                                   let surface = regions.surface,
                                   let steps = surface.cursorSteps(at: surface.convert(tap.location, from: nil),
                                                                   screen: screen, cursor: cursor) {
                                    for _ in 0..<abs(steps) { sendKey(steps < 0 ? "left" : "right") }
                                    UISelectionFeedbackGenerator().selectionChanged()
                                } else if enabled, !composing, !historyBlocked, !viewport.dragging,
                                        initialSize == nil, page == nil, replayText == nil,
                                        let link = historyLink, let origin, let scope,
                                        frozen == nil || link.remoteScrolling,
                                        let surface = regions.surface,
                                        let hit = surface.mouseHit(at: surface.convert(tap.location, from: nil), screen: screen),
                                        link.remoteScrolling || !hit.line.trimmingCharacters(in: .whitespaces).hasPrefix("› "),
                                        !scope.isEmpty || link.remoteScrolling {
                                    link.click(hit, scope: scope, origin: origin)
                                    return
                                }
                                if enabled && frozen == nil {
                                    if let openConversation { openConversation() }
                                    else { typing = true }
                                }
                            }
                        })
                        .id("screen")
                }
                .overlay(alignment: .top) { historyStatus }
                .task(id: historyHint) {
                    guard historyHint else { return }
                    try? await Task.sleep(for: .seconds(4))
                    if !Task.isCancelled { historyHint = false }
                }
                .defaultScrollAnchor(typing ? .topLeading : .bottomLeading)
                .scrollDismissesKeyboard(.interactively)
                .task {
                    if let restoredAnchor, frozen != nil, page == nil {
                        await Task.yield()
                        guard !Task.isCancelled, frozen != nil, !viewport.dragging else { return }
                        reader.scrollTo("screen", anchor: restoredAnchor)
                    }
                }
                .simultaneousGesture(DragGesture(minimumDistance: 4)
                    .updating($touching) { _, active, _ in active = true }
                    .onChanged { value in
                        viewport.dragging = true
                        trackEdge(value.translation)
                        if viewport.pending != nil { viewport.pending = nil }
                        if value.translation.height > 6 && viewport.bottom - viewport.top > 1 && viewport.bottom > 1 && frozen == nil { frozen = screen }
                    }
                    .onEnded { value in
                        defer { endDrag() }
                        if viewport.lastWheelUp != nil { return }
                        let delta = value.translation
                        if !usesWheel && viewport.top >= -4 && delta.height > max(24, abs(delta.width)) && initialSize == nil {
                            earlier()
                            return
                        }
                        let start = CGPoint(x: value.startLocation.x - 14, y: value.startLocation.y - viewport.top - 15)
                        if wrap && frozen == nil && initialSize == nil && !typing && !composing &&
                            !regions.frames.contains(where: { $0.contains(start) }) {
                            swipe(value.translation)
                        }
                        if let link = historyLink, link.remoteScrolling || !link.replay.isEmpty {
                            if !usesWheel && viewport.bottom <= 2 && -delta.height > max(24, abs(delta.width)) &&
                                initialSize == nil && !historyBlocked && !composing {
                                link.readNewer()
                            }
                        } else if value.translation.height < -6 && viewport.bottom <= 2 && frozen != nil { frozen = nil }
                    })
                .onChange(of: touching) { _, active in
                    if !active && viewport.dragging { endDrag() }
                }
                .onDisappear { endDrag() }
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
                .onChange(of: frozen == nil) { _, live in
                    if live {
                        historyHint = false
                        viewport.pending = nil
                        follow(reader)
                    }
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
                            if let link = historyLink { link.returnToBottom() }
                            else { frozen = nil }
                            follow(reader)
                        } label: {
                            Image(systemName: "arrow.down.to.line")
                                .font(.callout.bold()).frame(width: 44, height: 44)
                                .background(.regularMaterial, in: Circle())
                                .accessibilityLabel("回到底部")
                        }.padding(12)
                    }
                }
            }
        }
    }
}
