"""Installed font choices for terminal cells and source text."""
from PyQt6.QtGui import QFont, QFontDatabase, QFontMetricsF


def supports_grid(family):
    # Some CJK fonts have single- and double-width glyphs and Qt does
    # not classify them as fixed pitch. Check their ASCII advances too.
    metrics = QFontMetricsF(QFont(family, 16))
    width = metrics.horizontalAdvance("W")
    return width > 0 and all(
        abs(metrics.horizontalAdvance(chr(code)) - width) < 0.05 for code in range(32, 127)
    )


def content_font(default, family, size):
    font = QFont(default)
    if (family and family in QFontDatabase.families(QFontDatabase.WritingSystem.Latin)
            and supports_grid(family)):
        font.setFamilies([family])
    font.setPointSize(size)
    return font


def default_editor_font():
    font = QFont()
    font.setFamilies(["Menlo", "Consolas", "Cascadia Mono",
                      "DejaVu Sans Mono", "Courier New"])
    font.setPointSize(12)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    return font
