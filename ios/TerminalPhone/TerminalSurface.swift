import SwiftUI
import UIKit

// Keep the terminal snapshot read-only. Only the IME owns local composing text.
@MainActor
final class TerminalKeyboard: UITextView, UITextViewDelegate {
    var sendText: (String) -> Void = { _ in }
    var sendKey: (String) -> Void = { _ in }
    var focusChanged: (Bool) -> Void = { _ in }
    var composingChanged: (Bool) -> Void = { _ in }
    var expectsDictation: () -> Bool = { UITextInputContext.current()?.isDictationInputExpected == true }
    private var pendingSpeech: Task<Void, Never>?
    private var sustainedSpeech = false
    private var marking = false
    private(set) var composing = false

    init() {
        super.init(frame: .zero, textContainer: nil)
        delegate = self
        textContainerInset = .zero
        textContainer.lineFragmentPadding = 0
        autocorrectionType = .no
        autocapitalizationType = .none
        spellCheckingType = .no
        smartQuotesType = .no
        smartDashesType = .no
        smartInsertDeleteType = .no
        textContentType = .none
        backgroundColor = .clear
        textColor = .white
        tintColor = .clear
        accessibilityLabel = "终端键盘"
    }

    required init?(coder: NSCoder) { fatalError() }

    override func setMarkedText(_ markedText: String?, selectedRange: NSRange) {
        marking = true
        super.setMarkedText(markedText, selectedRange: selectedRange)
        marking = false
        consume()
    }

    override func unmarkText() {
        super.unmarkText()
        consume()
    }

    override func deleteBackward() {
        if !hasText && markedTextRange == nil { sendKey("backspace") }
        else { super.deleteBackward() }
    }

    override func paste(_ sender: Any?) {
        guard markedTextRange == nil else { return }
        // UIKit may otherwise deliver a one-line paste as insertText("\n").
        if let value = UIPasteboard.general.string { sendText(value) }
    }

    override func insertText(_ text: String) {
        // The input context can change between insertion and UIKit's delegate callback.
        if expectsDictation() {
            holdSpeech()
        } else if markedTextRange == nil && (text == "\n" || text == "\r") {
            if pendingSpeech != nil {
                finishSpeech()
                return // Never execute an unreviewed phrase with the same keystroke.
            }
            sendKey("return")
            return
        }
        super.insertText(text)
        consume()
    }

    override func pressesBegan(_ presses: Set<UIPress>, with event: UIPressesEvent?) {
        if markedTextRange == nil, presses.count == 1, let key = presses.first?.key {
            let arrows: [UIKeyboardHIDUsage: String] = [
                .keyboardLeftArrow: "left", .keyboardRightArrow: "right",
                .keyboardUpArrow: "up", .keyboardDownArrow: "down",
                .keyboardEscape: "escape", .keyboardTab: "tab"
            ]
            if let name = arrows[key.keyCode] { sendKey(name); return }
        }
        super.pressesBegan(presses, with: event)
    }

    func textView(_ textView: UITextView, shouldChangeTextIn range: NSRange, replacementText text: String) -> Bool {
        if expectsDictation() { holdSpeech() }
        return true
    }

    func textViewDidChange(_ textView: UITextView) { consume() }
    func textViewDidBeginEditing(_ textView: UITextView) { focusChanged(true) }
    func textViewDidEndEditing(_ textView: UITextView) {
        cancelSpeech()
        focusChanged(false)
    }

    func cancelSpeech() {
        guard let pendingSpeech else { return }
        pendingSpeech.cancel()
        sustainedSpeech = false
        self.pendingSpeech = nil
        text = ""
        showComposition(false)
    }

    private func finishSpeech() {
        pendingSpeech?.cancel()
        sustainedSpeech = false
        pendingSpeech = nil
        consume(finishingSpeech: true)
    }

    // UIKit can deliver unmarked words while still revising the same phrase.
    // Keep its native text range intact until dictation has settled. A pause
    // alone is not a reason to clear the range or send a partial command.
    private func holdSpeech() {
        pendingSpeech?.cancel()
        pendingSpeech = Task { [weak self] in
            do {
                // An input-mode transition can briefly clear the hint. Require
                // consecutive quiet samples, resetting on any new edit or positive hint.
                var quiet = 0
                repeat {
                    try await Task.sleep(for: .milliseconds(60))
                    guard let self, !Task.isCancelled else { return }
                    if self.expectsDictation() {
                        self.sustainedSpeech = true
                        quiet = 0
                        continue
                    }
                    // A lone onset hint can disappear while UIKit starts recording.
                    // Once recording persists across samples, settle edits promptly.
                    quiet += 1
                    if quiet >= (self.sustainedSpeech ? 4 : 12) {
                        self.finishSpeech()
                        return
                    }
                } while !Task.isCancelled
            } catch { return }
        }
    }

    private func showComposition(_ marked: Bool) {
        if composing != marked {
            composing = marked
            superview?.setNeedsLayout()
            tintColor = marked ? .systemOrange : .clear
            composingChanged(marked)
        }
    }

    private func consume(finishingSpeech: Bool = false) {
        guard !marking else { return }
        if pendingSpeech != nil || (hasText && expectsDictation()) || (finishingSpeech && markedTextRange != nil) {
            showComposition(true)
            holdSpeech()
            return
        }
        let marked = markedTextRange != nil
        showComposition(marked)
        guard !marked, let value = text, !value.isEmpty else { return }
        text = ""
        // The keyboard can include a final Return in the last dictation
        // update. It must neither execute the line nor turn it into a paste.
        if finishingSpeech {
            let phrase = value.trimmingCharacters(in: .newlines)
            guard !phrase.isEmpty else { return }
            if !phrase.contains(where: { $0.isNewline }) {
                sendText(phrase)
                return
            }
        }
        sendText(value)
    }
}

struct TerminalSurface: UIViewRepresentable {
    let screen: String
    let colors: [[Int]]
    let cursor: Int?
    let holdCaret: Bool
    let size: CGFloat
    let wrap: Bool
    let availableWidth: CGFloat
    let enabled: Bool
    @Binding var typing: Bool
    @Binding var composing: Bool
    @Binding var caret: CGRect
    let sendText: (String) -> Void
    let sendKey: (String) -> Void

    let inspect: (String, Int) -> Void
    let regions: Regions
    var photos: [Link.PastedPhoto] = []
    var paused = false

    final class Regions {
        weak var surface: Surface?
        var frames: [CGRect] = []
    }

    func makeUIView(context: Context) -> Surface { Surface() }

    func updateUIView(_ view: Surface, context: Context) {
        view.pinReaderEdges()
        view.regions = regions
        regions.surface = view
        view.render(screen, colors: colors, cursor: cursor, size: size, holdCaret: holdCaret,
                    width: wrap ? availableWidth : nil, paused: paused)
        view.showPreviews(photos)
        view.inspect = inspect
        if !enabled { view.input.cancelSpeech() }
        view.input.sendText = enabled ? sendText : { _ in }
        view.input.sendKey = enabled ? sendKey : { _ in }
        view.input.focusChanged = { focused in
            DispatchQueue.main.async { if typing != focused { typing = focused } }
        }
        view.input.composingChanged = { marked in
            DispatchQueue.main.async { if composing != marked { composing = marked } }
        }
        view.positionChanged = { rect in
            DispatchQueue.main.async { if caret != rect { caret = rect } }
        }
        view.enabled = enabled
        view.output.isUserInteractionEnabled = !enabled
        view.setKeyboardFocus(enabled && typing)
    }

    static func dismantleUIView(_ view: Surface, coordinator: ()) {
        view.input.cancelSpeech()
        view.input.sendText = { _ in }
        view.input.sendKey = { _ in }
        view.setKeyboardFocus(false)
        view.input.resignFirstResponder()
    }

    func sizeThatFits(_ proposal: ProposedViewSize, uiView: Surface, context: Context) -> CGSize? {
        let width = wrap ? max(1, proposal.width ?? 320) : 100000
        let measured = uiView.measure(width: width)
        return CGSize(width: wrap ? width : ceil(measured.width) + 3, height: ceil(measured.height) + 2)
    }

    final class Surface: UIView {
        // SwiftUI's size-based bounce still stretches long screens. Only
        // configure the enclosing reader, never the text or code subviews.
        override func didMoveToWindow() {
            super.didMoveToWindow()
            if window != nil { pinReaderEdges() }
        }

        func pinReaderEdges() {
            var ancestor = superview
            while let view = ancestor {
                if let reader = view as? UIScrollView {
                    if reader.bounces { reader.bounces = false }
                    return
                }
                ancestor = view.superview
            }
        }

        // Reuse TextKit 1 layout across measurements of the same snapshot.
        let output = TerminalOutput(usingTextLayoutManager: false)
        var inspect: (String, Int) -> Void = { _, _ in }

        // TextKit soft wraps do not change the string. Directory reflow can
        // insert hard breaks, which must not advance the source row.
        private var insertedBreaks = IndexSet()

        func sourceRow(at point: CGPoint) -> Int? {
            guard let position = output.closestPosition(to: point) else { return nil }
            let index = output.offset(from: output.beginningOfDocument, to: position)
            let row = output.text.utf16.prefix(index).filter { $0 == 10 }.count
            return row - insertedBreaks.count(in: 0..<row)
        }

        struct MouseHit {
            let row: Int
            let offset: Int
            let line: String
        }

        // Hit the actual glyph, not the nearest insertion point. TextKit may
        // wrap a source row or draw it in a separately scrolling table.
        func mouseHit(at point: CGPoint, screen: String) -> MouseHit? {
            guard content.utf8.elementsEqual(screen.utf8), bounds.contains(point) else { return nil }
            let block = blocks.first { $0.view.frame.contains(point) }
            let view = block?.view.label ?? output
            let local = view.convert(point, from: self)
            let layout = view.layoutManager
            let glyph = layout.glyphIndex(for: local, in: view.textContainer)
            guard glyph < layout.numberOfGlyphs,
                  layout.boundingRect(forGlyphRange: NSRange(location: glyph, length: 1),
                                      in: view.textContainer).contains(local) else { return nil }
            let index = layout.characterIndexForGlyph(at: glyph) + (block?.range.location ?? 0)
            let display = output.textStorage.string
            guard index < display.utf16.count, (display as NSString).character(at: index) != 10,
                  let map = TerminalColors.offsets(from: display, to: content) else { return nil }
            let source = content as NSString
            let original = map.isEmpty ? index : map[index]
            guard original < source.length, source.character(at: original) == (display as NSString).character(at: index)
            else { return nil }
            let start = source.rangeOfComposedCharacterSequence(at: original).location
            let prefix = content.utf16.prefix(start)
            let row = prefix.filter { $0 == 10 }.count
            let line = content.components(separatedBy: "\n")[row]
            let offset = prefix.reversed().prefix(while: { $0 != 10 }).count
            guard offset < line.utf16.count else { return nil }
            return MouseHit(row: row, offset: offset, line: line)
        }

        // Map a tap only within the live prompt. Sending cursor keys on an
        // arbitrary output row could change a shell history or a menu selection.
        static func promptSteps(_ text: String, cursor: Int, tap: Int) -> Int? {
            let ns = text as NSString
            guard cursor != tap, min(cursor, tap) >= 0, max(cursor, tap) <= ns.length else { return nil }
            let row = ns.lineRange(for: NSRange(location: cursor, length: 0))
            guard tap >= row.location, tap < NSMaxRange(row) || tap == ns.length else { return nil }
            let line = ns.substring(with: row)
            let trimmed = line.drop(while: { $0 == " " })
            guard trimmed.hasPrefix("› ") else { return nil }
            let first = row.location + line.utf16.count - trimmed.utf16.count + 2
            let path = NSRange(location: min(cursor, tap), length: abs(cursor - tap))
            guard path.location >= first, ns.rangeOfComposedCharacterSequences(for: path) == path else { return nil }
            let span = ns.substring(with: path)
            guard !span.contains(where: { $0.isNewline }), span.count <= 32,
                  !photoMarker.matches(in: text, range: row).contains(where: {
                      NSIntersectionRange(path, $0.range).length > 0
                  }) else { return nil }
            return tap < cursor ? -span.count : span.count
        }

        func cursorSteps(at point: CGPoint, screen: String, cursor: Int) -> Int? {
            guard enabled, input.isFirstResponder, !input.composing, !input.hasText,
                  lastCursor == cursor, content == screen, let offset,
                  let position = output.closestPosition(to: point) else { return nil }
            let caret = output.caretRect(for: position)
            guard caret.insetBy(dx: -pointSize, dy: -2).contains(point) else { return nil }
            let index = output.offset(from: output.beginningOfDocument, to: position)
            return Self.promptSteps(output.text, cursor: offset, tap: index)
        }

        // Use the actual TextKit line fragments so reflow above the prompt
        // cannot move an image over the input or over terminal output.
        private var tiles: [(id: UUID, image: UIImageView)] = []
        private var previewRows: (first: Int, prompt: Int, marker: NSRange)?
        private var previewIDs: [UUID] = []
        private var previewDirty = true

        func showPreviews(_ photos: [Link.PastedPhoto]) {
            let ids = photos.map(\.id)
            guard previewDirty || ids != previewIDs else { return }
            previewDirty = false
            previewIDs = ids
            previewRows = nil
            var active: [Link.PastedPhoto] = []
            if !photos.isEmpty, let offset, let text = output.text,
               let slot = Self.previewSlot(in: text, cursor: offset), slot.count == photos.count {
                let start = composerStart((slot.first, slot.prompt))
                previewRows = (start, slot.prompt, slot.marker)
                active = photos
            }
            var previous = tiles
            tiles = active.enumerated().map { i, photo in
                if let index = previous.firstIndex(where: { $0.id == photo.id }) {
                    let tile = previous.remove(at: index)
                    tile.image.accessibilityLabel = "输入区图片 \(i + 1)"
                    return tile
                }
                let thumbnail = UIImageView()
                thumbnail.contentMode = .scaleAspectFit
                thumbnail.clipsToBounds = true
                thumbnail.layer.cornerRadius = 6
                thumbnail.backgroundColor = UIColor.black.withAlphaComponent(0.18)
                thumbnail.isAccessibilityElement = true
                thumbnail.accessibilityLabel = "输入区图片 \(i + 1)"
                insertSubview(thumbnail, belowSubview: bar)
                Task { [weak thumbnail] in
                    let decoded = await Task.detached(priority: .userInitiated) {
                        PhotoEncoder.thumbnail(photo.data, pixels: 360)
                    }.value
                    if let decoded { thumbnail?.image = UIImage(cgImage: decoded) }
                }
                return (photo.id, thumbnail)
            }
            for old in previous { old.image.removeFromSuperview() }
            setNeedsLayout()
        }

        // A missing or clipped prompt is not evidence that attachments were removed.
        static func composerMarkers(in text: String, cursor: Int) -> (prompt: Int, ranges: [NSRange])? {
            let string = text as NSString
            guard cursor >= 0, cursor <= string.length else { return nil }
            var prompt = string.lineRange(for: NSRange(location: cursor, length: 0)).location
            while prompt > 0 {
                let row = string.lineRange(for: NSRange(location: prompt, length: 0))
                if string.substring(with: row).trimmingCharacters(in: .whitespaces).hasPrefix("›") { break }
                prompt = string.lineRange(for: NSRange(location: prompt - 1, length: 0)).location
            }
            guard string.substring(from: prompt).trimmingCharacters(in: .whitespaces).hasPrefix("›") else { return nil }
            let matches = photoMarker.matches(in: text, range: NSRange(location: prompt, length: string.length - prompt))
            guard matches.enumerated().allSatisfy({ index, match in
                string.substring(with: match.range(at: 1)) == String(index + 1)
            }) else { return nil }
            return (prompt, matches.map(\.range))
        }

        static func previewSlot(in text: String, cursor: Int) -> (first: Int, prompt: Int, count: Int, marker: NSRange)? {
            guard let (prompt, ranges) = composerMarkers(in: text, cursor: cursor),
                  let marker = ranges.first else { return nil }
            let string = text as NSString
            var first = prompt
            for _ in 0..<6 {
                guard first > 0 else { break }
                let row = string.lineRange(for: NSRange(location: first - 1, length: 0))
                guard string.substring(with: row).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { break }
                first = row.location
            }
            return first < prompt ? (first, prompt, ranges.count, marker) : nil
        }

        private func composerStart(_ rows: (first: Int, prompt: Int)) -> Int {
            var first = rows.first
            // Exclude the blank separator above the colored composer.
            if !rowColors.isEmpty {
                let text = output.textStorage.string as NSString
                let line = text.substring(to: rows.prompt).utf8.reduce(0) { $1 == 10 ? $0 + 1 : $0 }
                var row = line - insertedBreaks.count(in: 0..<line)
                if let color = rowColors[row] {
                    first = rows.prompt
                    while first > rows.first, row > 0, rowColors[row - 1] == color {
                        first = text.lineRange(for: NSRange(location: first - 1, length: 1)).location
                        row -= 1
                    }
                }
            }
            return first
        }

        private func layoutPreviews() {
            guard let rows = previewRows, !tiles.isEmpty else { return }
            let layout = output.layoutManager
            func top(_ index: Int) -> CGFloat {
                layout.lineFragmentRect(forGlyphAt: layout.glyphIndexForCharacter(at: index), effectiveRange: nil).minY
            }
            let bottom = top(rows.prompt)
            let glyphs = layout.glyphRange(forCharacterRange: rows.marker, actualCharacterRange: nil)
            let marker = layout.boundingRect(forGlyphRange: glyphs, in: output.textContainer)
            let natural = marker.minY < bottom + marker.height ? max(4, marker.minX) : 6
            let left = natural + CGFloat(tiles.count) * 44 <= bounds.width ? natural : 4
            let gap: CGFloat = tiles.count > 6 ? 2 : 5
            let width = min(max(60, marker.width), (bounds.width - left - 4 + gap) / CGFloat(tiles.count) - gap)
            let height = min(96, bottom - top(rows.first) - 10)
            let hidden = height < 28 || width < 14
            for (index, tile) in tiles.enumerated() {
                tile.image.isHidden = hidden
                if !hidden {
                    tile.image.frame = CGRect(x: left + CGFloat(index) * (width + gap),
                                              y: bottom - height - 5, width: width, height: height)
                }
            }
        }

        func previewID(at point: CGPoint) -> UUID? {
            if let tile = tiles.first(where: { !$0.image.isHidden && $0.image.frame.contains(point) }) {
                return tile.id
            }
            guard !previewIDs.isEmpty, let offset, hitsPhoto(at: point),
                  let markers = Self.composerMarkers(in: output.textStorage.string, cursor: offset),
                  markers.ranges.count == previewIDs.count else { return nil }
            let location = output.layoutManager.characterIndex(for: point, in: output.textContainer,
                                                               fractionOfDistanceBetweenInsertionPoints: nil)
            return markers.ranges.firstIndex { NSLocationInRange(location, $0) }.map { previewIDs[$0] }
        }

        // Hit-test only the printed marker, not the whole row or trailing whitespace.
        func hitsPhoto(at point: CGPoint) -> Bool {
            let layout = output.layoutManager
            let index = layout.characterIndex(for: point, in: output.textContainer,
                                               fractionOfDistanceBetweenInsertionPoints: nil)
            let text = output.textStorage.string as NSString
            guard index < text.length else { return false }
            let area = NSRange(location: max(0, index - 24), length: min(text.length, index + 24) - max(0, index - 24))
            guard let range = Self.photoMarker.matches(in: text as String, range: area)
                .first(where: { NSLocationInRange(index, $0.range) })?.range else { return false }
            let glyphs = layout.glyphRange(forCharacterRange: range, actualCharacterRange: nil)
            return layout.boundingRect(forGlyphRange: glyphs, in: output.textContainer).insetBy(dx: -2, dy: -3).contains(point)
        }
        private static let photoMarker = try! NSRegularExpression(pattern: #"\[(?:Image|图片)\s*#(\d{1,8})\]"#)

        @objc private func inspectRow(_ gesture: UILongPressGestureRecognizer) {
            guard gesture.state == .began, let row = sourceRow(at: gesture.location(in: output)) else { return }
            inspect(content, row)
        }

        private var measurement: (width: CGFloat, size: CGSize)?

        func measure(width: CGFloat) -> CGSize {
            if let measurement, measurement.width == width { return measurement.size }
            let size = output.sizeThatFits(CGSize(width: width, height: .greatestFiniteMagnitude))
            measurement = (width, size)
            return size
        }

        let input = TerminalKeyboard()
        let bar = UIView()
        var enabled = false {
            didSet {
                for block in blocks { block.view.label.isUserInteractionEnabled = !enabled }
            }
        }
        var regions = Regions()
        private(set) var blocks: [(range: NSRange, view: TerminalBlock)] = []
        var positionChanged: (CGRect) -> Void = { _ in }
        private var wantsKeyboard = false

        func setKeyboardFocus(_ focused: Bool) {
            guard focused != wantsKeyboard else { return }
            wantsKeyboard = focused
            // Keyboard changes resize the enclosing scroll view. Finish the
            // current SwiftUI update before starting that layout pass.
            DispatchQueue.main.async { [weak self] in
                guard let self, self.wantsKeyboard == focused else { return }
                if focused { self.input.becomeFirstResponder() }
                else { self.input.resignFirstResponder() }
            }
        }

        private var offset: Int?
        private var caretHidden = false
        private var content = ""
        private var lastColors: [[Int]] = []
        private var lastWidth: CGFloat?
        private var lastCursor: Int?
        private var pointSize: CGFloat = 0

        init() {
            super.init(frame: .zero)
            isOpaque = false
            output.isEditable = false
            output.isScrollEnabled = false
            output.backgroundColor = .clear
            output.textContainerInset = .zero
            output.textContainer.lineFragmentPadding = 0
            output.accessibilityIdentifier = "terminal.output"
            addSubview(output)
            addGestureRecognizer(UILongPressGestureRecognizer(target: self, action: #selector(inspectRow(_:))))
            bar.backgroundColor = .systemOrange
            bar.isUserInteractionEnabled = false
            addSubview(bar)
            addSubview(input)
        }

        required init?(coder: NSCoder) { fatalError() }

        func render(_ text: String, colors: [[Int]] = [], cursor: Int?, size: CGFloat, holdCaret: Bool, width: CGFloat?,
                    paused: Bool = false) {
            // A drag freezes the existing snapshot. Preserve the protected prompt
            // row and its mapped offset; only the caret's visibility changes.
            if caretHidden != paused {
                caretHidden = paused
                setNeedsLayout()
            }
            let sameText = content.utf8.elementsEqual(text.utf8)
            let cursor = paused && sameText ? lastCursor : cursor
            if colors != lastColors || !sameText || pointSize != size || lastWidth != width || lastCursor != cursor {
                previewDirty = true
                lastColors = colors
                lastWidth = width
                lastCursor = cursor
                content = text
                pointSize = size
                let font = UIFont.monospacedSystemFont(ofSize: size, weight: .regular)
                let advance = (" " as NSString).size(withAttributes: [.font: font]).width
                let rows = text.components(separatedBy: "\n")
                rowColors.removeAll(keepingCapacity: true)
                for run in colors.prefix(1024) where run.count == 2 && rows.indices.contains(run[0]) && (0...0xffffff).contains(run[1]) {
                    rowColors[run[0]] = TerminalColors.color(run[1])
                }
                let panels = IndexSet(rowColors.keys)
                let plan = TerminalLayout(rows, capacity: ((width ?? 0) - 3) / advance, cursor: cursor, panels: panels)
                let (display, mapped, breaks, pairedScales) = TerminalColumns.fit(rows, plan: plan, cursor: cursor, width: (width ?? 0) - 2) {
                    CGFloat($0.reduce(0) { $0 + TerminalGrid.cells($1) }) * advance
                }
                insertedBreaks = breaks
                if !holdCaret { offset = mapped }
                let style = NSMutableParagraphStyle()
                style.lineSpacing = 4
                style.lineBreakMode = .byCharWrapping
                measurement = nil
                let styled = NSMutableAttributedString(string: display, attributes: [
                    .font: font, .foregroundColor: UIColor(white: 0.92, alpha: 1), .paragraphStyle: style
                ])
                TerminalGrid.apply(to: styled, font: font, width: width, style: style, pairedScales: pairedScales)
                TerminalColors.apply(colors, source: text, to: styled)
                arrange(plan, text: styled, style: style, font: font)
                output.original = text
                output.attributedText = styled
                panelSize = nil
                setNeedsLayout()
                // Screen echoes (including pasted images) must not restyle the
                // native editor while UIKit is revising its first phrase.
                if input.font != font { input.font = font }
                invalidateIntrinsicContentSize()
            }
            if !holdCaret && cursor == nil && offset != nil {
                offset = nil
                setNeedsLayout()
            }
        }

        // Keep one paragraph per original row under each scrollable block.
        // TextKit still owns selection offsets, hit testing and vertical layout.
        private func arrange(_ plan: TerminalLayout, text: NSMutableAttributedString,
                             style: NSParagraphStyle, font: UIFont) {
            var old = blocks
            blocks.removeAll(keepingCapacity: true)
            defer { for block in old { block.view.removeFromSuperview() } }
            dividers = plan.dividers
            guard !plan.rules.isEmpty || !plan.horizontal.isEmpty else { return }
            let clipped = style.mutableCopy() as! NSMutableParagraphStyle
            clipped.lineBreakMode = .byClipping
            let separator = clipped.mutableCopy() as! NSMutableParagraphStyle
            separator.lineSpacing = 0
            separator.minimumLineHeight = 8
            separator.maximumLineHeight = 8
            let value = style.mutableCopy() as! NSMutableParagraphStyle
            value.lineBreakMode = .byWordWrapping
            value.firstLineHeadIndent = 14
            value.headIndent = 14
            value.paragraphSpacing = 5
            var starts = [0]
            for (index, unit) in text.string.utf16.enumerated() where unit == 10 { starts.append(index + 1) }
            starts.append(text.length + 1)
            var source = [0]
            for i in 1..<(starts.count - 1) where !insertedBreaks.contains(i - 1) { source.append(i) }
            source.append(starts.count - 1)
            func range(_ rows: Range<Int>) -> NSRange {
                let start = starts[source[rows.lowerBound]]
                return NSRange(location: start, length: starts[source[rows.upperBound]] - start - 1)
            }
            for i in plan.stacked.keys {
                let label = starts[source[i]]
                let detail = starts[source[i] + 1]
                text.addAttribute(.font, value: UIFont.monospacedSystemFont(ofSize: font.pointSize, weight: .semibold),
                                  range: NSRange(location: label, length: detail - label - 1))
                text.addAttribute(.paragraphStyle, value: value,
                                  range: NSRange(location: detail, length: starts[source[i + 1]] - detail - 1))
            }
            for i in plan.rules {
                let span = range(i..<(i + 1))
                text.addAttribute(.paragraphStyle, value: clipped, range: span)
                if dividers.contains(i) {
                    // Keep the original rule for selection and offsets. Draw a single
                    // hairline independent of its spaces, length and font fallback.
                    text.addAttributes([.foregroundColor: UIColor.clear, .paragraphStyle: separator,
                                        .backgroundColor: UIColor.clear], range: span)
                }
            }
            for rows in plan.horizontal {
                let span = range(rows)
                text.addAttribute(.paragraphStyle, value: clipped, range: span)
                let part = text.attributedSubstring(from: span)
                let view: TerminalBlock
                if let index = old.firstIndex(where: { $0.view.label.text.utf8.elementsEqual(part.string.utf8) }) {
                    view = old.remove(at: index).view
                } else {
                    view = TerminalBlock()
                    view.label.isUserInteractionEnabled = !enabled
                    insertSubview(view, aboveSubview: output)
                }
                view.update(part)
                blocks.append((span, view))
            }
        }

        private var rowColors = [Int: UIColor]()

        // Use TextKit's actual line fragments, including soft wraps and empty
        // lines. Column reflow can insert extra newlines within one source row.
        // A draw(_:) override allocates a retina bitmap for the entire scrollback,
        // even for plain text. Only keep solid layers for actual colored bands.
        private var panelSize: CGSize?
        private var bands: [CALayer] = []
        private var dividers = IndexSet()

        private func layoutPanels() {
            guard panelSize != bounds.size else { return }
            panelSize = bounds.size
            var count = 0
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            defer {
                while bands.count > count { bands.removeLast().removeFromSuperlayer() }
                CATransaction.commit()
            }
            func paint(_ color: UIColor, from top: CGFloat, to bottom: CGFloat) {
                if count > 0, bands[count - 1].backgroundColor == color.cgColor,
                   abs(bands[count - 1].frame.maxY - top) < 0.01 {
                    bands[count - 1].frame.size.height = bottom - bands[count - 1].frame.minY
                    return
                }
                if count == bands.count {
                    let band = CALayer()
                    layer.insertSublayer(band, below: output.layer)
                    bands.append(band)
                }
                bands[count].backgroundColor = color.cgColor
                bands[count].frame = CGRect(x: 0, y: top, width: bounds.width, height: bottom - top)
                count += 1
            }
            guard !rowColors.isEmpty || !dividers.isEmpty else { return }
            let layout = output.layoutManager
            layout.ensureLayout(for: output.textContainer)
            var row = 0
            var line = 0
            var start = 0
            func fill(until end: Int) {
                guard end > start else { return }
                if dividers.contains(row) {
                    let glyph = layout.glyphIndexForCharacter(at: start)
                    let y = layout.lineFragmentRect(forGlyphAt: glyph, effectiveRange: nil).midY.rounded()
                    paint(UIColor(white: 1, alpha: 0.16), from: y, to: y + 0.5)
                    return
                }
                guard let color = rowColors[row] else { return }
                let first = layout.glyphIndexForCharacter(at: start)
                let last = layout.glyphIndexForCharacter(at: end - 1)
                let top = layout.lineFragmentRect(forGlyphAt: first, effectiveRange: nil).minY
                let bottom = layout.lineFragmentRect(forGlyphAt: last, effectiveRange: nil).maxY
                paint(color, from: top, to: bottom)
            }
            for (index, unit) in output.text.utf16.enumerated() where unit == 10 {
                defer { line += 1 }
                if insertedBreaks.contains(line) { continue }
                fill(until: index + 1)
                start = index + 1
                row += 1
            }
            // The final empty cursor row has no glyph, even for an empty screen.
            if start == output.textStorage.length, let color = rowColors[row] {
                let extra = layout.extraLineFragmentRect
                let box = extra.height > 0 ? extra : output.caretRect(for: output.endOfDocument)
                paint(color, from: box.minY, to: box.maxY)
            } else {
                fill(until: output.textStorage.length)
            }
        }

        override func layoutSubviews() {
            super.layoutSubviews()
            output.frame = bounds
            layoutPanels()
            layoutPreviews()
            regions.frames = blocks.map { span, view in
                let layout = output.layoutManager
                let first = layout.glyphIndexForCharacter(at: span.location)
                let last = layout.glyphIndexForCharacter(at: NSMaxRange(span) - 1)
                let top = layout.lineFragmentRect(forGlyphAt: first, effectiveRange: nil).minY
                let bottom = layout.lineFragmentRect(forGlyphAt: last, effectiveRange: nil).maxY
                view.frame = CGRect(x: 0, y: top, width: bounds.width, height: bottom - top)
                return view.frame
            }
            bar.isHidden = caretHidden || offset == nil || input.composing
            let end = output.textStorage.length
            let index = min(end, max(0, offset ?? end))
            guard let position = output.position(from: output.beginningOfDocument, offset: index) else { return }
            var rect = output.caretRect(for: position)
            rect.size.width = 2
            rect.size.height = max(pointSize, rect.height)
            bar.frame = rect
            // A transparent editor at the real caret gives iOS a native IME anchor.
            let x = min(rect.minX, max(0, bounds.width - 80))
            input.frame = CGRect(x: x, y: rect.minY, width: max(80, min(280, bounds.width - x)),
                                 height: rect.height + 4)
            // Let the terminal panel show through. Only cover existing text
            // (e.g. a prompt hint) with the same row color while composing.
            var backdrop = UIColor.clear
            if input.composing, index < end {
                let string = output.textStorage.string as NSString
                if string.character(at: index) != 10 {
                    let row = sourceRow(at: CGPoint(x: rect.midX, y: rect.midY))
                    backdrop = row.flatMap { rowColors[$0] } ?? UIColor(Ink.canvas)
                }
            }
            if input.backgroundColor != backdrop { input.backgroundColor = backdrop }
            input.isUserInteractionEnabled = enabled && input.isFirstResponder
            positionChanged(rect)
        }
    }
}

// UIKit substitutes proportional fallback fonts even in a monospaced run.
// Keep each grapheme intact and adjust its advance, never the source offsets.
enum TerminalGrid {
    static func cells(_ character: Character) -> Int {
        if character.isASCII { return 1 }
        let scalars = character.unicodeScalars
        let first = scalars.first!
        if first.properties.isEmojiPresentation || scalars.contains("\u{fe0f}") { return 2 }
        switch first.value {
        case 0x1100...0x115f, 0x2329...0x232a, 0x2e80...0x303e, 0x3040...0xa4cf,
             0xac00...0xd7a3, 0xf900...0xfaff, 0xfe10...0xfe19, 0xfe30...0xfe6f,
             0xff01...0xff60, 0xffe0...0xffe6, 0x1b000...0x1b2ff, 0x20000...0x3fffd:
            return 2
        default: return 1
        }
    }

    // A terminal snapshot has no semantic markup. Require structural evidence
    // before changing glyph advances. Indentation alone is common in prose.
    static func codeRows(_ rows: [String]) -> IndexSet {
        var code = IndexSet()
        var fence: String?
        for (i, row) in rows.enumerated() {
            let line = row.drop(while: { $0 == " " || $0 == "\t" })
            if let marker = fence {
                code.insert(i)
                if line.hasPrefix(marker) { fence = nil }
            } else if line.hasPrefix("```") || line.hasPrefix("~~~") {
                fence = String(line.prefix(3))
                code.insert(i)
            } else if line.hasPrefix("├─") || line.hasPrefix("└─") || line.hasPrefix("│")
                        || (line.hasPrefix("|") && line.dropFirst().contains("|"))
                        || line.hasSuffix("{") || line.hasSuffix(";")
                        || line.range(of: #"^(?:(?:let|var|const|val) +)?[a-zA-Z_][a-zA-Z_0-9.]* += +"#,
                                      options: .regularExpression) != nil && !line.hasSuffix("。")
                        || line.hasPrefix("//") || line.hasPrefix("def ") || line.hasPrefix("func ") {
                code.insert(i)
            }
        }
        return code
    }

    private static func columnStart(_ row: String) -> Int? {
        guard row.contains("  ") else { return nil }
        var column = 0, gap = 0
        for c in row {
            if c == " " { gap += 1 }
            else {
                if gap >= 2 && column > gap { return column }
                gap = 0
            }
            column += cells(c)
        }
        return nil
    }

    static func apply(to text: NSMutableAttributedString, font: UIFont, width: CGFloat?,
                      style: NSParagraphStyle, pairedScales: [Int: CGFloat]) {
        let rows = text.string.components(separatedBy: "\n")
        let advance = (" " as NSString).size(withAttributes: [.font: font]).width
        var grid = codeRows(rows)
        let columns = rows.map(columnStart)
        for i in rows.indices.dropFirst() where columns[i] != nil && columns[i] == columns[i - 1] {
            grid.insert(i - 1)
            grid.insert(i)
        }
        var scales = Array(repeating: CGFloat(1), count: rows.count)
        var compact: [Int: IndexSet] = [:]
        if text.string.contains("───") {
            let lengths = rows.map { $0.reduce(0) { $0 + cells($1) } }
            for i in rows.indices where rows[i].contains("───") {
                let rule = rows[i]
                guard rule.allSatisfy({ $0 == "─" || $0 == " " }) else { continue }
                let fit = width.map { ($0 - 3) / (CGFloat(lengths[i]) * advance) } ?? 1
                let scale = fit >= 0.8 && fit < 1 ? fit : 1
                grid.insert(i)
                scales[i] = scale
                let parts = rule.split(separator: " ")
                guard parts.count >= 2 else { continue }
                let indent = rule.prefix(while: { $0 == " " })
                let boundary = indent.count + parts[0].count
                func belongs(_ index: Int) -> Bool {
                    guard rows.indices.contains(index), lengths[index] > boundary,
                          lengths[index] <= lengths[i], rows[index].hasPrefix(indent),
                          !rows[index].contains("───") else { return false }
                    var column = 0
                    for c in rows[index] {
                        if column >= boundary { return column == boundary && c == " " }
                        column += cells(c)
                    }
                    return false
                }
                var members = [i]
                for direction in [-1, 1] {
                    var j = i + direction
                    while belongs(j) {
                        members.append(j)
                        grid.insert(j)
                        j += direction
                    }
                }
                // Tighten only shared indentation and separator spaces. Keep
                // one full cell between columns and leave copied text intact.
                let gap = rule.dropFirst(boundary).prefix(while: { $0 == " " }).count
                var padding = IndexSet(integersIn: 0..<indent.count)
                if gap > 1 { padding.insert(integersIn: boundary..<(boundary + gap - 1)) }
                let saved = fit < 1 ? CGFloat(padding.count) * 0.5 : 0
                let ratio = fit * CGFloat(lengths[i]) / (CGFloat(lengths[i]) - saved)
                for member in members {
                    scales[member] = ratio >= 0.8 ? min(1, ratio) : 1
                    if saved > 0 && ratio >= 0.8 { compact[member] = padding }
                }
            }
        }
        for (row, scale) in pairedScales {
            grid.insert(row)
            scales[row] = scale
            compact[row] = nil
        }
        var offset = 0
        let prose = style.mutableCopy() as! NSMutableParagraphStyle
        prose.lineBreakMode = .byWordWrapping
        var adjustments: [CGFloat: [Character: CGFloat]] = [:]
        text.beginEditing()
        defer { text.endEditing() }
        for (i, row) in rows.enumerated() {
            let scale = scales[i]
            let padding = compact[i]
            guard grid.contains(i) else {
                // Let TextKit keep closing punctuation with the preceding word.
                let range = NSRange(location: offset, length: row.utf16.count)
                text.addAttribute(.paragraphStyle, value: prose, range: range)
                offset += range.length + 1
                continue
            }
            if scale == 1 && padding == nil && !row.contains("/") && !row.contains("\\")
                && row.utf8.allSatisfy({ $0 < 128 }) {
                offset += row.utf8.count + 1
                continue
            }
            let face = scale == 1 ? font : font.withSize(font.pointSize * scale)
            let cell = scale == 1 ? advance : (" " as NSString).size(withAttributes: [.font: face]).width
            if scale != 1 {
                text.addAttribute(.font, value: face, range: NSRange(location: offset, length: row.utf16.count))
            }
            var column = 0
            for c in row {
                defer {
                    offset += c.utf16.count
                    if padding != nil { column += cells(c) }
                }
                if c == " ", padding?.contains(column) == true {
                    text.addAttribute(.kern, value: -cell / 2, range: NSRange(location: offset, length: 1))
                }
                guard !c.isASCII else { continue }
                let delta: CGFloat
                if let cached = adjustments[scale]?[c] { delta = cached }
                else {
                    // Measuring punctuation alone lets iOS trim it at a line edge.
                    // Use the same explicit tracking as the grid, away from both edges.
                    let span = ("M\(c)M" as NSString).size(withAttributes: [.font: face, .kern: 0]).width
                    delta = CGFloat(cells(c) + 2) * cell - span
                    adjustments[scale, default: [:]][c] = delta
                }
                if abs(delta) > 0.001 {
                    text.addAttribute(.kern, value: delta, range: NSRange(location: offset, length: c.utf16.count))
                }
            }
            offset += 1
        }
    }
}

// Reflow only runs of aligned columns. Keep the source snapshot intact for
// copying and translate the desktop UTF-16 caret past any replaced padding.
enum TerminalColumns {
    static func fit(_ source: [String], plan: TerminalLayout, cursor: Int?, width: CGFloat,
                    measure: (String) -> CGFloat) -> (String, Int?, IndexSet, [Int: CGFloat]) {
        var rows = source
        let space = measure(" ")
        guard width > 0, space > 0 else { return (source.joined(separator: "\n"), cursor, [], [:]) }
        let columns = rows.enumerated().map { i, line -> (step: Int, fields: [String])? in
            guard !plan.protected.contains(i), line.first != " ", !line.contains("───"), line.contains("  ") else { return nil }

            // A full-width entry may leave only one separating space. Infer
            // the stride from the second word and verify subsequent gaps.
            var step = 0
            var cell = 0
            var fields = [String]()
            var fieldStart = line.startIndex
            var previous = line.startIndex
            for word in line.split(separator: " ") {
                let gap = line.distance(from: previous, to: word.startIndex)
                cell += gap
                if step == 0 && gap > 0 { step = cell }
                if step > 0 && cell == (fields.count + 1) * step {
                    fields.append(String(line[fieldStart..<previous]))
                    fieldStart = word.startIndex
                } else if gap >= 2 {
                    return nil
                }
                cell += Int((measure(String(word)) / space).rounded())
                previous = word.endIndex
            }
            guard !fields.isEmpty else { return nil }
            fields.append(String(line[fieldStart...]))
            return (step, fields)
        }
        var index = 0
        var original = 0
        var inserted = IndexSet()
        var pairedScales = [Int: CGFloat]()
        var mapped = cursor
        while index < rows.count {
            let first = index
            index += 1
            if let column = columns[first] {
                while index < rows.count, let next = columns[index], column.step == next.step {
                    index += 1
                }
            }
            let block = rows[first..<index]
            let length = block.reduce(0) { $0 + $1.utf16.count + 1 }
            defer { original += length }
            if let line = plan.paired[first]?.text ?? plan.stacked[first] {
                let displayedRow = first + inserted.count
                if let pair = plan.paired[first] { pairedScales[displayedRow] = pair.scale }
                else { inserted.insert(displayedRow) }
                if let cursor, cursor > original {
                    mapped = mapped.map { $0 + line.utf16.count - rows[first].utf16.count }
                }
                rows[first] = line
                continue
            }
            guard block.count >= 2, block.contains(where: { measure($0) > width }) else { continue }

            // Use one column width for the whole block, even on shorter rows.
            let fields = columns[first..<index].compactMap { $0?.fields }
            let widest = fields.joined().map(measure).max() ?? width
            let stride = ceil(widest / space) + 2
            let count = max(1, Int((width / space + 2) / stride))
            for (i, items) in zip(first..<index, fields) {
                var line = ""
                for (j, item) in items.enumerated() {
                    if j > 0 {
                        if j.isMultiple(of: count) {
                            inserted.insert(i + inserted.count)
                            line += "\n"
                        }
                        else {
                            let padding = Int(stride - ceil(measure(items[j - 1]) / space))
                            line += String(repeating: " ", count: padding)
                        }
                    }
                    line += item
                }
                if let cursor, cursor > original {
                    mapped = mapped.map { $0 + line.utf16.count - rows[i].utf16.count }
                }
                rows[i] = line
            }
        }
        return (rows.joined(separator: "\n"), mapped, inserted, pairedScales)
    }
}

// Desktop offsets use UTF-16, as does TextKit. Column fitting changes only
// spaces and line breaks. Translate the endpoints once per layout.
enum TerminalColors {
    static func color(_ rgb: Int) -> UIColor {
        UIColor(red: CGFloat(rgb >> 16 & 255) / 255, green: CGFloat(rgb >> 8 & 255) / 255,
                blue: CGFloat(rgb & 255) / 255, alpha: 1)
    }

    static func offsets(from source: String, to destination: String) -> [Int]? {
        guard !source.utf8.elementsEqual(destination.utf8) else { return [] }
        let dest = Array(destination.utf16)
        var mapping = [Int]()
        var j = 0
        for unit in source.utf16 {
            if unit != 32 && unit != 10 {
                while j < dest.count && (dest[j] == 32 || dest[j] == 10) { j += 1 }
                guard j < dest.count && dest[j] == unit else { return nil }
            }
            mapping.append(j)
            if j < dest.count && dest[j] == unit { j += 1 }
        }
        mapping.append(dest.count)
        return mapping
    }

    static func apply(_ runs: [[Int]], source: String, to output: NSMutableAttributedString) {
        guard !runs.isEmpty else { return }
        let length = source.utf16.count
        guard let mapping = offsets(from: source, to: output.string) else { return }
        for run in runs.prefix(1024) where run.count == 4 {
            let start = run[0], count = run[1]
            guard start >= 0, start < length, count > 0, count <= length - start else { continue }
            let from = mapping.isEmpty ? start : mapping[start]
            let to = mapping.isEmpty ? start + count : mapping[start + count]
            guard from < to, to <= output.length else { continue }
            let range = NSRange(location: from, length: to - from)
            if run[3] >= 0 { output.addAttribute(.backgroundColor, value: color(run[3]), range: range) }
            var fg = run[2] >= 0 ? run[2] : 0xebebeb
            let bg = run[3] >= 0 ? run[3] : 0x101216
            func brightness(_ rgb: Int) -> Int {
                ((rgb >> 16 & 255) * 299 + (rgb >> 8 & 255) * 587 + (rgb & 255) * 114) / 1000
            }
            if abs(brightness(fg) - brightness(bg)) < 45 { fg = brightness(bg) > 130 ? 0x101216 : 0xeeeeee }
            output.addAttribute(.foregroundColor, value: color(fg), range: range)
        }
    }
}
