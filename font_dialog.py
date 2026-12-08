"""Font selection with a shell-free preview drawn by the terminal renderer."""
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QFontDatabase
from PyQt6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QLabel,
                             QPlainTextEdit, QVBoxLayout)

from content_fonts import content_font, css_family, default_editor_font, interface_font, supports_grid
from i18n import t
from terminal_widget import TerminalWidget


class ContentFontDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle(t("fonts.title").rstrip("…"))
        layout = QVBoxLayout(self)
        size = window._content_point_size
        families = [name for name in QFontDatabase.families(QFontDatabase.WritingSystem.Latin)
                    if not QFontDatabase.isPrivateFamily(name) and supports_grid(name)]

        def selector(key, current, choices):
            label = QLabel(t(key))
            layout.addWidget(label)
            combo = QComboBox()
            combo.addItem(t("toolbar.gui_font_auto"), "")
            for name in choices:
                combo.addItem(name, name)
            combo.setCurrentIndex(max(0, combo.findData(current)))
            label.setBuddy(combo)
            combo.setAccessibleName(label.text())
            layout.addWidget(combo)
            return combo

        ui_families = [name for name in QFontDatabase.families()
                       if not QFontDatabase.isPrivateFamily(name)]
        self.interface = selector("fonts.interface", window._gui_font_family, ui_families)
        ui_sample = QLabel("   ·   ".join(t(key) for key in ("menu.file", "menu.view", "menu.terminal")))
        layout.addWidget(ui_sample)

        def preview_interface():
            font = interface_font(self.interface.currentData())
            if window._gui_font_size:
                font.setPointSize(window._gui_font_size)
            ui_sample.setFont(font)
            ui_sample.setStyleSheet("font-family: %s;" % css_family(font.families()[0]))

        preview_interface()
        self.interface.currentIndexChanged.connect(preview_interface)
        self.terminal = selector("fonts.terminal", window._terminal_font_family, families)
        self.preview = TerminalWidget(self)
        theme = window.THEMES[window.current_theme]
        self.preview.bg_color = QColor(theme['terminal_bg'])
        self.preview.fg_color = QColor(theme['terminal_fg'])
        self.preview.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.preview.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.preview.apply_font_size(size)
        self.preview.apply_font_family(self.terminal.currentData())
        self.preview.stream.feed("$ ls ~/项目/demo\r\n┌────────┬────┐\r\n"
                                 "│ 中文   │ 42 │\r\n└────────┴────┘")
        self.preview.setFixedHeight(round(self.preview.char_height * 5 + 12))
        layout.addWidget(self.preview)
        self.terminal.currentIndexChanged.connect(self._preview_terminal)

        self.editor = selector("fonts.editor", window._editor_font_family, families)
        sample = QPlainTextEdit("def total(items):\n    return len(items)  # 数量  0O 1lI")
        sample.setReadOnly(True)
        sample.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)

        def preview_editor():
            sample.setFont(content_font(default_editor_font(), self.editor.currentData(), size))
            sample.setFixedHeight(3 * sample.fontMetrics().lineSpacing() + 18)

        preview_editor()
        self.editor.currentIndexChanged.connect(preview_editor)
        layout.addWidget(sample)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(490, self.sizeHint().height())

    def _preview_terminal(self):
        self.preview.apply_font_family(self.terminal.currentData())
        self.preview.setFixedHeight(round(self.preview.char_height * 5 + 12))

    def families(self):
        return self.terminal.currentData(), self.editor.currentData(), self.interface.currentData()
