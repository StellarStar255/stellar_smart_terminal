import SwiftUI
import UIKit

// Keep the terminal snapshot read-only. Only the IME owns local composing text.
@MainActor
final class TerminalKeyboard: UITextView, UITextViewDelegate {
    var sendText: (String) -> Void = { _ in }
    var sendKey: (String) -> Void = { _ in }
    var focusChanged: (Bool) -> Void = { _ in }
    var composingChanged: (Bool) -> Void = { _ in }
    private var marking = false
    private var composing = false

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

    override func insertText(_ text: String) {
        if markedTextRange == nil && (text == "\n" || text == "\r") {
            sendKey("return")
        } else {
            super.insertText(text)
            consume()
        }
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

    func textViewDidChange(_ textView: UITextView) { consume() }
    func textViewDidBeginEditing(_ textView: UITextView) { focusChanged(true) }
    func textViewDidEndEditing(_ textView: UITextView) { focusChanged(false) }

    private func consume() {
        guard !marking else { return }
        let marked = markedTextRange != nil
        if composing != marked {
            composing = marked
            backgroundColor = marked ? .secondarySystemBackground : .clear
            tintColor = marked ? .systemOrange : .clear
            composingChanged(marked)
        }
        guard !marked, let value = text, !value.isEmpty else { return }
        text = ""
        if value == "\n" || value == "\r" { sendKey("return") }
        else { sendText(value) }
    }
}

struct TerminalSurface: UIViewRepresentable {
    let screen: String
    let cursor: Int?
    let holdCaret: Bool
    let size: CGFloat
    let wrap: Bool
    let enabled: Bool
    @Binding var typing: Bool
    @Binding var composing: Bool
    @Binding var caret: CGRect
    let sendText: (String) -> Void
    let sendKey: (String) -> Void

    func makeUIView(context: Context) -> Surface { Surface() }

    func updateUIView(_ view: Surface, context: Context) {
        view.render(screen, cursor: cursor, size: size, holdCaret: holdCaret)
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
        view.input.sendText = { _ in }
        view.input.sendKey = { _ in }
        view.setKeyboardFocus(false)
        view.input.resignFirstResponder()
    }

    func sizeThatFits(_ proposal: ProposedViewSize, uiView: Surface, context: Context) -> CGSize? {
        let width = wrap ? max(1, proposal.width ?? 320) : 100000
        let measured = uiView.output.sizeThatFits(CGSize(width: width, height: .greatestFiniteMagnitude))
        return CGSize(width: wrap ? width : ceil(measured.width) + 3, height: ceil(measured.height) + 2)
    }

    final class Surface: UIView {
        let output = UITextView()
        let input = TerminalKeyboard()
        let bar = UIView()
        var enabled = false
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
        private var content = ""
        private var pointSize: CGFloat = 0

        init() {
            super.init(frame: .zero)
            output.isEditable = false
            output.isScrollEnabled = false
            output.backgroundColor = .clear
            output.textContainerInset = .zero
            output.textContainer.lineFragmentPadding = 0
            output.accessibilityIdentifier = "terminal.output"
            addSubview(output)
            bar.backgroundColor = .systemOrange
            bar.isUserInteractionEnabled = false
            addSubview(bar)
            addSubview(input)
        }

        required init?(coder: NSCoder) { fatalError() }

        func render(_ text: String, cursor: Int?, size: CGFloat, holdCaret: Bool) {
            if content != text || pointSize != size {
                content = text
                pointSize = size
                let font = UIFont.monospacedSystemFont(ofSize: size, weight: .regular)
                let style = NSMutableParagraphStyle()
                style.lineSpacing = 4
                style.lineBreakMode = .byCharWrapping
                output.attributedText = NSAttributedString(string: text, attributes: [
                    .font: font, .foregroundColor: UIColor(white: 0.92, alpha: 1), .paragraphStyle: style
                ])
                input.font = font
                invalidateIntrinsicContentSize()
            }
            if !holdCaret { offset = cursor }
            setNeedsLayout()
        }

        override func layoutSubviews() {
            super.layoutSubviews()
            output.frame = bounds
            bar.isHidden = offset == nil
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
            input.isUserInteractionEnabled = enabled && input.isFirstResponder
            positionChanged(rect)
        }
    }
}
