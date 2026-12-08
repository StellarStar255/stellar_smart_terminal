"""Font selection with live samples for the UI, terminal and editor."""
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QFontDatabase
from PyQt6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFrame,
                             QGridLayout, QLabel, QSizePolicy, QVBoxLayout)

from content_fonts import content_font, css_family, default_editor_font, interface_font, supports_grid
from i18n import t
from terminal_widget import TerminalWidget


class ContentFontDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle(t("fonts.title").rstrip("…"))
        theme = window.THEMES[window.current_theme]
        size = window._content_point_size
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 14)
        layout.setSpacing(14)

        panel = QFrame()
        panel.setObjectName("fontSettings")
        layout.addWidget(panel)
        grid = QGridLayout(panel)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        grid.setColumnStretch(1, 1)
        button_text = "#131313" if QColor(theme["accent"]).lightnessF() > .57 else "#ffffff"
        self.setStyleSheet(f"""
            QFrame#fontSettings {{
                background: {theme['bg_dark']}; border: 1px solid {theme['border']};
                border-radius: 9px;
            }}
            QFrame#fontRule {{ background: {theme['border']}; border: none; }}
            QLabel#fontLabel {{ background: transparent; color: {theme['text']}; font-weight: 600; }}
            QComboBox {{ min-height: 24px; }}
            QDialogButtonBox QPushButton {{
                padding: 5px 15px; min-width: 62px; border-radius: 5px;
                color: {theme['text']}; background: {theme['bg_light']};
                border: 1px solid {theme['border']};
            }}
            QDialogButtonBox QPushButton:hover {{ background: {theme['bg_hover']}; }}
            QPushButton#confirmFont {{ background: {theme['accent']}; color: {button_text}; border: none; }}
            QPushButton#confirmFont:hover {{ background: {theme['accent_hover']}; }}
            QDialogButtonBox QPushButton:focus {{ border: 2px solid {theme['accent']}; }}
        """)

        def selector(row, key, current, choices):
            controls = QVBoxLayout()
            controls.setContentsMargins(14, 10, 16, 10)
            controls.setSpacing(5)
            controls.addStretch()
            label = QLabel(t(key))
            label.setObjectName("fontLabel")
            controls.addWidget(label)
            combo = QComboBox()
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(15)
            combo.addItem(t("toolbar.gui_font_auto"), "")
            for name in choices:
                combo.addItem(name, name)
            combo.setCurrentIndex(max(0, combo.findData(current)))
            label.setBuddy(combo)
            combo.setAccessibleName(label.text())
            combo.setToolTip(combo.currentText())
            combo.currentTextChanged.connect(combo.setToolTip)
            controls.addWidget(combo)
            controls.addStretch()
            grid.addLayout(controls, row, 0)
            if row:
                rule = QFrame()
                rule.setObjectName("fontRule")
                rule.setFixedHeight(1)
                grid.addWidget(rule, row - 1, 0, 1, 2)
            return combo

        def add_sample(row, widget, background):
            frame = QFrame()
            frame.setObjectName("fontSample")
            frame.setStyleSheet(f"QFrame#fontSample {{ background: {background}; border-radius: 5px; }}")
            inner = QVBoxLayout(frame)
            inner.setContentsMargins(8, 5, 8, 5)
            inner.addWidget(widget)
            outer = QVBoxLayout()
            outer.setContentsMargins(0, 8, 9, 8)
            outer.addWidget(frame)
            grid.addLayout(outer, row, 1)

        ui_families = [name for name in QFontDatabase.families()
                       if not QFontDatabase.isPrivateFamily(name)]
        families = [name for name in QFontDatabase.families(QFontDatabase.WritingSystem.Latin)
                    if not QFontDatabase.isPrivateFamily(name) and supports_grid(name)]
        self.interface = selector(0, "fonts.interface", window._gui_font_family, ui_families)
        ui_sample = QLabel("    ".join(t(key) for key in ("menu.file", "menu.view", "menu.terminal")))
        ui_sample.setWordWrap(True)
        add_sample(0, ui_sample, theme["bg_medium"])

        def preview_interface():
            font = interface_font(self.interface.currentData())
            if window._gui_font_size:
                font.setPointSize(window._gui_font_size)
            ui_sample.setFont(font)
            ui_sample.setStyleSheet(f"background: transparent; color: {theme['text']};"
                                    f"font-family: {css_family(font.families()[0])};")

        preview_interface()
        self.interface.currentIndexChanged.connect(preview_interface)
        self.terminal = selector(2, "fonts.terminal", window._terminal_font_family, families)
        self.preview = TerminalWidget(self)
        self.preview.bg_color = QColor(theme['terminal_bg'])
        self.preview.fg_color = QColor(theme['terminal_fg'])
        self.preview.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.preview.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.preview.apply_font_size(size)
        self.preview.stream.feed("$ ls ~/项目/demo\r\n  main.py\r\n  中文说明.md")
        self._preview_terminal()
        add_sample(2, self.preview, theme["terminal_bg"])
        self.terminal.currentIndexChanged.connect(self._preview_terminal)

        self.editor = selector(4, "fonts.editor", window._editor_font_family, families)
        code = QLabel(f"<span style='color:{theme['accent']}'>def</span> total(items):<br>"
                      f"&nbsp;&nbsp;&nbsp;&nbsp;<span style='color:{theme['accent']}'>return</span>"
                      f" len(items)<br><span style='color:{theme['text_dim']}'># 数量 · 0O 1lI</span>")
        code.setStyleSheet(f"background: transparent; color: {theme['text']};")
        code.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        add_sample(4, code, theme["bg_medium"])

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
        self.resize(max(520, min(840, 240 + code.fontMetrics().horizontalAdvance("    return len(items)  "))),
                    self.sizeHint().height())

    def _preview_terminal(self):
        self.preview.apply_font_family(self.terminal.currentData())
        self.preview.setFixedHeight(round(self.preview.char_height * 3) + self.preview.PADDING * 2 + 2)

    def families(self):
        return self.terminal.currentData(), self.editor.currentData(), self.interface.currentData()
