"""Installed font choices for terminal cells and source text."""
import sys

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


def interface_font(family):
    # 全局字体 - 根据平台使用系统默认字体
    if sys.platform == "win32":
        font = QFont("Segoe UI", 10)
        font.setFamilies(["Segoe UI", "Segoe UI Emoji", "Segoe UI Symbol"])
    elif sys.platform == "darwin":
        font = QFont(".AppleSystemUIFont", 13)
    else:
        # Linux: 提供完整的字体回退链，避免因缺少字体而使用 CJK 变体导致数字显示异常
        font = QFont("Noto Sans", 11)
        font.setFamilies([
            "Noto Sans",          # Google Noto 标准无衬线
            "Ubuntu",             # Ubuntu 默认
            "DejaVu Sans",        # 几乎所有 Linux 发行版都有
            "Liberation Sans",    # Fedora/RHEL 常见
            "Cantarell",          # GNOME 默认
            "Droid Sans",         # Android/早期 Linux
            "Noto Color Emoji",   # Emoji 支持
        ])
    font.setStyleHint(QFont.StyleHint.SansSerif)
    if family and family in QFontDatabase.families():
        font.setFamilies([family, *[f for f in font.families() if f != family]])
    return font


def css_family(family):
    return '"' + family.replace('\\', '\\\\').replace('"', '\\"') + '"'


def apply_interface_font(app, family):
    font = interface_font(family)
    if not hasattr(app, '_base_interface_style'):
        app._base_interface_style = app.styleSheet()
    style = app._base_interface_style
    if family and font.families()[0] == family:
        # Qt caches fonts on styled controls. Give those controls a family
        # rule while leaving code editors and terminal painting independent.
        style += """
            QLabel, QAbstractButton, QComboBox, QMenu, QMenuBar, QTabBar,
            QHeaderView, QAbstractItemView, QLineEdit, QGroupBox,
            QAbstractSpinBox, QStatusBar, QToolTip { font-family: %s; }
        """ % css_family(family)
    app.setFont(font)
    if app.styleSheet() != style:
        app.setStyleSheet(style)
