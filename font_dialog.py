"""Font selection with live samples for the UI, terminal and editor."""
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QFontDatabase
from PyQt6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFrame,
                             QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout)

from content_fonts import content_font, css_family, default_editor_font, interface_font, supports_grid
from i18n import t
from terminal_widget import TerminalWidget
from widgets import CenteredComboBox


class ContentFontDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle(t("fonts.title").rstrip("…"))
        theme = window.THEMES[window.current_theme]
        size = window._content_point_size
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 16)
        layout.setSpacing(18)

        canvas = QFrame()
        canvas.setObjectName("fontCanvas")
        layout.addWidget(canvas)
        samples = QVBoxLayout(canvas)
        samples.setContentsMargins(1, 1, 1, 1)
        samples.setSpacing(0)
        menu = QFrame()
        menu.setObjectName("sampleMenu")
        menu_row = QHBoxLayout(menu)
        menu_row.setContentsMargins(14, 8, 14, 8)
        samples.addWidget(menu)
        panes = QHBoxLayout()
        panes.setContentsMargins(7, 10, 14, 10)
        panes.setSpacing(12)
        samples.addLayout(panes)

        selectors = QHBoxLayout()
        selectors.setSpacing(12)
        layout.addLayout(selectors)
        button_text = "#131313" if QColor(theme["accent"]).lightnessF() > .57 else "#ffffff"
        self.setStyleSheet(f"""
            QFrame#fontCanvas {{
                background: {theme['terminal_bg']}; border: 1px solid {theme['border']};
                border-radius: 10px;
            }}
            QFrame#sampleMenu {{
                background: {theme['bg_medium']}; border: none;
                border-top-left-radius: 9px; border-top-right-radius: 9px;
                border-bottom: 1px solid {theme['border']};
            }}
            QFrame#paneRule {{ background: {theme['border']}; border: none; }}
            QLabel#fontLabel {{ background: transparent; color: {theme['text']}; }}
            QComboBox {{
                color: {theme['text']}; background: {theme['bg_medium']};
                border: 1px solid {theme['border']}; border-radius: 6px;
                padding: 4px 8px; min-height: 18px;
            }}
            QComboBox:hover {{ border-color: {theme['text_dim']}; }}
            QComboBox:focus {{ border-color: {theme['accent']}; }}
            QComboBox::drop-down {{ border: none; width: 22px; }}
            QComboBox::down-arrow {{ image: none; }}
            QDialogButtonBox QPushButton {{
                padding: 4px 13px; min-width: 48px; border-radius: 6px;
                color: {theme['text']}; background: transparent; border: 1px solid transparent;
            }}
            QDialogButtonBox QPushButton:hover {{ background: {theme['bg_hover']}; }}
            QPushButton#confirmFont {{ background: {theme['accent']}; color: {button_text}; }}
            QPushButton#confirmFont:hover {{ background: {theme['accent_hover']}; }}
            QDialogButtonBox QPushButton:focus {{ border-color: {theme['text_dim']}; }}
        """)

        def selector(key, current, choices):
            controls = QVBoxLayout()
            controls.setSpacing(5)
            label = QLabel(t(key))
            label.setObjectName("fontLabel")
            controls.addWidget(label)
            combo = CenteredComboBox()
            combo.set_arrow_color(theme["text_dim"])
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(10)
            combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            combo.addItem(t("toolbar.gui_font_auto"), "")
            for name in choices:
                combo.addItem(name, name)
            combo.setCurrentIndex(max(0, combo.findData(current)))
            label.setBuddy(combo)
            combo.setAccessibleName(label.text())
            combo.setToolTip(combo.currentText())
            combo.currentTextChanged.connect(combo.setToolTip)
            controls.addWidget(combo)
            selectors.addLayout(controls, 1)
            return combo

        ui_families = [name for name in QFontDatabase.families()
                       if not QFontDatabase.isPrivateFamily(name)]
        families = [name for name in QFontDatabase.families(QFontDatabase.WritingSystem.Latin)
                    if not QFontDatabase.isPrivateFamily(name) and supports_grid(name)]
        self.interface = selector("fonts.interface", window._gui_font_family, ui_families)
        ui_sample = QLabel("    ".join(t(key) for key in ("menu.file", "menu.view", "menu.terminal")))
        ui_sample.setWordWrap(True)
        menu_row.addWidget(ui_sample, 1)
        filename = QLabel("main.py")
        filename.setStyleSheet(f"color: {theme['text_dim']}; background: transparent;")
        menu_row.addWidget(filename)

        def preview_interface():
            font = interface_font(self.interface.currentData())
            if window._gui_font_size:
                font.setPointSize(window._gui_font_size)
            ui_sample.setFont(font)
            ui_sample.setStyleSheet(f"background: transparent; color: {theme['text']};"
                                    f"font-family: {css_family(font.families()[0])};")

        preview_interface()
        self.interface.currentIndexChanged.connect(preview_interface)
        self.terminal = selector("fonts.terminal", window._terminal_font_family, families)
        self.preview = TerminalWidget(self)
        self.preview.bg_color = QColor(theme['terminal_bg'])
        self.preview.fg_color = QColor(theme['terminal_fg'])
        self.preview.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.preview.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.preview.apply_font_size(size)
        self.preview.stream.feed("$ ls ~/项目/demo\r\n  main.py\r\n  中文说明.md")
        self._preview_terminal()
        panes.addWidget(self.preview, 1)
        rule = QFrame()
        rule.setObjectName("paneRule")
        rule.setFixedWidth(1)
        panes.addWidget(rule)
        self.terminal.currentIndexChanged.connect(self._preview_terminal)

        self.editor = selector("fonts.editor", window._editor_font_family, families)
        code = QLabel(f"<span style='color:{theme['accent']}'>def</span> total(items):<br>"
                      f"&nbsp;&nbsp;&nbsp;&nbsp;<span style='color:{theme['accent']}'>return</span>"
                      f" len(items)<br><span style='color:{theme['text_dim']}'># 数量 · 0O 1lI</span>")
        code.setStyleSheet(f"background: transparent; color: {theme['text']};")
        code.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        panes.addWidget(code, 1)

        def preview_editor():
            font = content_font(default_editor_font(), self.editor.currentData(), size)
            code.setFont(font)
            code.setStyleSheet(f"background: transparent; color: {theme['text']};"
                               f"font-size: {size}pt; font-family: "
                               + ", ".join(css_family(f) for f in font.families()) + ";")

        preview_editor()
        self.editor.currentIndexChanged.connect(preview_editor)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setObjectName("confirmFont")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(max(540, min(960, 98 + 2 * code.fontMetrics().horizontalAdvance("    return len(items)  "))),
                    self.sizeHint().height())

    def _preview_terminal(self):
        self.preview.apply_font_family(self.terminal.currentData())
        self.preview.setFixedHeight(round(self.preview.char_height * 3) + self.preview.PADDING * 2 + 2)

    def families(self):
        return self.terminal.currentData(), self.editor.currentData(), self.interface.currentData()
