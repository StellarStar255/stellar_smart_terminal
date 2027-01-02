import UIKit

// Indices refer to the desktop rows. A rule supplies exact cell boundaries,
// so a space in a label or a double-width grapheme cannot split a field.
struct TerminalLayout {
    var stacked = [Int: String]()
    var paired = [Int: (text: String, scale: CGFloat)]()
    var dividers = IndexSet()
    var horizontal = [Range<Int>]()
    var protected = IndexSet()
    var rules = IndexSet()

    init(_ rows: [String], capacity: CGFloat, cursor: Int?, panels: IndexSet) {
        guard capacity > 0 else { return }
        var excluded = panels
        if let cursor {
            var start = 0
            for (i, row) in rows.enumerated() {
                start += row.utf16.count + 1
                if cursor < start { excluded.insert(i); break }
            }
        }
        let code = TerminalGrid.codeRows(rows)
        protected = excluded.union(code)
        let lengths = rows.map { $0.reduce(0) { $0 + TerminalGrid.cells($1) } }
        func overflows(_ range: Range<Int>) -> Bool {
            range.contains { CGFloat(lengths[$0]) > capacity }
        }
        for range in code.subtracting(excluded).rangeView where overflows(range) {
            horizontal.append(range)
        }

        var visited = IndexSet()
        for i in rows.indices where !protected.contains(i) && !visited.contains(i) {
            let rule = rows[i]
            guard let dash = rule.first(where: { $0 != " " }), "─━-=".contains(dash),
                  rule.contains(String(repeating: dash, count: 3)),
                  rule.allSatisfy({ $0 == dash || $0 == " " }) else { continue }
            rules.insert(i)
            let parts = rule.split(separator: " ")
            guard parts.count >= 2 else { continue }
            let left = rule.distance(from: rule.startIndex, to: parts[0].endIndex)
            let right = rule.distance(from: rule.startIndex, to: parts[1].startIndex)
            let indent = rule.prefix(while: { $0 == " " })
            var fields = [Int: (label: String, value: String, cells: Int)]()
            func member(_ j: Int) -> Bool {
                guard rows.indices.contains(j), !protected.contains(j) else { return false }
                let line = rows[j]
                if line == rule { return true }
                guard lengths[j] > right, line.hasPrefix(indent), !line.contains("\t"),
                      !line.allSatisfy({ $0 == dash || $0 == " " }) else { return false }
                var column = 0
                var split = line.startIndex
                for index in line.indices {
                    if column == right { split = index; break }
                    if column >= left && line[index] != " " { return false }
                    column += TerminalGrid.cells(line[index])
                    if column > right { return false }
                }
                let a = line[..<split].trimmingCharacters(in: CharacterSet(charactersIn: " "))
                let b = line[split...].trimmingCharacters(in: CharacterSet(charactersIn: " "))
                guard !a.isEmpty, !b.isEmpty else { return false }
                fields[j] = (a, b, a.reduce(0) { $0 + TerminalGrid.cells($1) })
                return true
            }
            var first = i, end = i + 1
            while member(first - 1) { first -= 1 }
            while member(end) { end += 1 }
            let block = first..<end
            visited.insert(integersIn: block)
            for j in block where rows[j] == rule { rules.insert(j) }
            guard !fields.isEmpty else { continue }
            protected.insert(integersIn: block)
            // Keep the existing compact grid if it can fit at 80% or larger.
            let saved = CGFloat(indent.count + right - left - 1) / 2
            let widest = CGFloat(lengths[block].max() ?? 0)
            let canCompact = dash == "─" && widest == CGFloat(lengths[i])
            if parts.count == 2 && widest > capacity {
                for j in block where rows[j] == rule { dividers.insert(j) }
            }
            guard (canCompact ? (widest - saved) * 0.8 : widest) > capacity else { continue }
            guard parts.count == 2 else {
                horizontal.append(block)
                continue
            }
            // Desktop rules include unused cell padding. Fit the actual content
            // of both columns as a unit, including results wider than the header.
            let labelWidth = fields.values.map(\.cells).max() ?? 0
            let valueWidth = fields.values.map { field in
                field.value.reduce(0) { $0 + TerminalGrid.cells($1) }
            }.max() ?? 0
            let stride = labelWidth + 2
            let ratio = min(1, capacity / CGFloat(stride + valueWidth))
            for (row, field) in fields {
                if ratio >= 0.85 {
                    let gap = String(repeating: " ", count: stride - field.cells)
                    paired[row] = (field.label + gap + field.value, ratio)
                } else {
                    stacked[row] = field.label + "\n" + field.value
                }
            }
        }
    }
}

// The outside reader owns vertical gestures. Only this block moves sideways.
final class TerminalBlock: UIScrollView {
    let label = UITextView(usingTextLayoutManager: false)
    private let edge = CAGradientLayer()
    private var lineWidth: CGFloat = 0

    init() {
        super.init(frame: .zero)
        backgroundColor = UIColor(Ink.canvas)
        showsVerticalScrollIndicator = false
        accessibilityIdentifier = "terminal.horizontal"
        label.isEditable = false
        label.isScrollEnabled = false
        label.textContainerInset = .zero
        label.textContainer.lineFragmentPadding = 0
        label.backgroundColor = .clear
        addSubview(label)
        edge.colors = [UIColor(Ink.canvas).withAlphaComponent(0).cgColor, UIColor(Ink.canvas).cgColor]
        edge.startPoint = CGPoint(x: 0, y: 0.5)
        edge.endPoint = CGPoint(x: 1, y: 0.5)
        layer.addSublayer(edge)
    }

    required init?(coder: NSCoder) { fatalError() }

    func update(_ part: NSAttributedString) {
        guard label.attributedText != part else { return }
        label.attributedText = part
        // Measure every line even when the first line is just a fence.
        label.textContainer.widthTracksTextView = false
        label.textContainer.heightTracksTextView = false
        label.textContainer.size = CGSize(width: 100000, height: CGFloat.greatestFiniteMagnitude)
        label.layoutManager.ensureLayout(for: label.textContainer)
        lineWidth = ceil(label.layoutManager.usedRect(for: label.textContainer).width) + 2
        setNeedsLayout()
    }

    override func gestureRecognizerShouldBegin(_ gesture: UIGestureRecognizer) -> Bool {
        if gesture === panGestureRecognizer {
            let velocity = panGestureRecognizer.velocity(in: self)
            if abs(velocity.y) > abs(velocity.x) { return false }
        }
        return super.gestureRecognizerShouldBegin(gesture)
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        let size = CGSize(width: max(bounds.width, lineWidth), height: bounds.height)
        if contentSize != size || label.bounds.size != size {
            contentSize = size
            label.frame = CGRect(origin: .zero, size: size)
        }
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        edge.frame = CGRect(x: bounds.maxX - 16, y: bounds.minY, width: 16, height: bounds.height)
        edge.isHidden = bounds.maxX >= lineWidth - 1
        CATransaction.commit()
    }
}

// Native selection in a frozen snapshot uses display offsets. Restore the
// original padding only between the selected endpoints.
final class TerminalOutput: UITextView {
    var original = ""

    func originalSelection(_ range: NSRange) -> String? {
        guard range.location != NSNotFound, range.length > 0, NSMaxRange(range) <= textStorage.length,
              let map = TerminalColors.offsets(from: textStorage.string, to: original), !map.isEmpty else { return nil }
        if range.length == textStorage.length { return original }
        let start = map[range.location]
        let last = NSMaxRange(range) - 1
        let unit = (textStorage.string as NSString).character(at: last)
        let end = unit == 32 || unit == 10 ? map[last + 1] : map[last] + 1
        guard end > start else { return nil }
        return (original as NSString).substring(with: NSRange(location: start, length: end - start))
    }

    override func copy(_ sender: Any?) {
        guard let selected = originalSelection(selectedRange) else { super.copy(sender); return }
        UIPasteboard.general.setItems([["public.utf8-plain-text": selected]], options: [.localOnly: true])
    }
}
