"""Font selection with live samples for the UI, terminal and editor."""
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QFontDatabase
from PyQt6.QtWidgets import (QBoxLayout, QComboBox, QDialog, QDialogButtonBox, QFrame,
                             QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget, QWIDGETSIZE_MAX)

from content_fonts import content_font, css_family, default_editor_font, interface_font, supports_grid
from i18n import t
from terminal_widget import TerminalWidget
from transfer_progress import ElidedLabel
from widgets import CenteredComboBox


class ContentFontDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self._preview_layout_timer = QTimer(self, singleShot=True)
        self._preview_layout_timer.timeout.connect(self._fit_preview_panes)
        self.setWindowTitle(t("fonts.title").rstrip("…"))
        theme = window.THEMES[window.current_theme]
        size = window._content_point_size
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 20)
        layout.setSpacing(22)

        canvas = QFrame()
        canvas.setObjectName("fontCanvas")
        layout.addWidget(canvas, 1)
        samples = QVBoxLayout(canvas)
        samples.setContentsMargins(1, 1, 1, 1)
        samples.setSpacing(0)
        menu = QFrame()
        menu.setObjectName("sampleMenu")
        menu.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        menu_row = QHBoxLayout(menu)
        menu_row.setContentsMargins(TerminalWidget.PADDING, 10, TerminalWidget.PADDING, 10)
        samples.addWidget(menu)
        body = self._preview_body = QWidget()
        body.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        panes = self._panes = QHBoxLayout(body)
        # The terminal renderer already insets its text by PADDING.
        panes.setContentsMargins(0, 6, TerminalWidget.PADDING, 14)
        panes.setSpacing(TerminalWidget.PADDING)
        samples.addWidget(body, 1)

        selectors = QHBoxLayout()
        selectors.setSpacing(16)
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
                padding: 5px 10px; min-height: 20px; combobox-popup: 0;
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
            controls.setSpacing(7)
            label = QLabel(t(key))
            label.setObjectName("fontLabel")
            label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            controls.addWidget(label)
            combo = CenteredComboBox()
            combo.set_arrow_color(theme["text_dim"])
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(10)
            combo.setMaxVisibleItems(14)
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
        ui_sample = ElidedLabel("    ".join(t(key) for key in ("menu.file", "menu.view", "menu.terminal")),
                               elide_mode=Qt.TextElideMode.ElideRight)
        ui_sample.setObjectName("menuFontSample")
        ui_sample.setToolTip(ui_sample.text())
        menu_row.addWidget(ui_sample, 1)
        filename = QLabel("main.py")
        menu_row.addWidget(filename)

        def preview_interface():
            font = interface_font(self.interface.currentData())
            if window._gui_font_size:
                font.setPointSize(window._gui_font_size)
            for label, color in ((ui_sample, theme["text"]), (filename, theme["text_dim"])):
                label.setFont(font)
                label.setStyleSheet(f"background: transparent; color: {color};"
                                    f"font-family: {css_family(font.families()[0])};"
                                    f"font-size: {font.pointSize()}pt;")

            menu_row.invalidate()
            menu.setFixedHeight(menu.sizeHint().height())

        preview_interface()
        self.interface.currentIndexChanged.connect(preview_interface)
        self.terminal = selector("fonts.terminal", window._terminal_font_family, families)
        self.preview = TerminalWidget(self)
        self.preview.bg_color = QColor(theme['terminal_bg'])
        self.preview.fg_color = QColor(theme['terminal_fg'])
        self.preview.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.preview.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.preview.apply_font_size(size)
        self.preview.stream.feed("$ ls ~/项目/demo\r\n  main.py\r\n  中文说明.md\r\n$ python main.py")
        panes.addWidget(self.preview, 1, Qt.AlignmentFlag.AlignTop)
        rule = self._pane_rule = QFrame()
        rule.setFixedWidth(1)
        rule.setObjectName("paneRule")
        panes.addWidget(rule)
        self.terminal.currentIndexChanged.connect(self._preview_terminal)

        self.editor = selector("fonts.editor", window._editor_font_family, families)
        code = self._code_sample = QLabel(f"<span style='color:{theme['accent']}'>def</span> total(items):<br>"
                      f"&nbsp;&nbsp;&nbsp;&nbsp;<span style='color:{theme['accent']}'>return</span>"
                      f" len(items)<br><br><span style='color:{theme['text_dim']}'># 数量 · 0O 1lI</span>")
        code.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        code.setContentsMargins(0, self.preview.PADDING, 0, 0)
        code.setStyleSheet(f"background: transparent; color: {theme['text']};")
        code.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        panes.addWidget(code, 1, Qt.AlignmentFlag.AlignTop)

        def preview_editor():
            font = content_font(default_editor_font(), self.editor.currentData(), size)
            code.setFont(font)
            code.setStyleSheet(f"background: transparent; color: {theme['text']};"
                               f"font-size: {size}pt; font-family: "
                               + ", ".join(css_family(f) for f in font.families()) + ";")

            self._fit_preview_panes()

        self._preview_terminal()
        preview_editor()
        self.editor.currentIndexChanged.connect(preview_editor)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setObjectName("confirmFont")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        screen = window.screen().availableGeometry()
        target_width = max(720, 116 + 2 * code.sizeHint().width())
        self.resize(min(target_width, screen.width() - 32), min(380, screen.height() - 64))
        # Decide side-by-side versus stacked using the final width before taking the height hint.
        self._fit_preview_panes()
        self.resize(self.width(), min(screen.height() - 64, max(380, self.sizeHint().height())))

    def _preview_terminal(self):
        self.preview.apply_font_family(self.terminal.currentData())
        self.preview.setFixedHeight(round(self.preview.char_height * 4) + self.preview.PADDING * 2 + 2)

        self._fit_preview_panes()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # A minimum-size change can resize the native window synchronously.
        # Refit after the current layout pass finishes updating both panes.
        self._preview_layout_timer.start(0)

    def _fit_preview_panes(self):
        outer = self.layout().contentsMargins()
        inner = self._panes.contentsMargins()
        width = self.width() - outer.left() - outer.right() - inner.left() - inner.right() - 2
        # The sample command occupies 16 cells, including two double-width glyphs.
        terminal_width = 2 * self.preview.PADDING + 16 * self.preview.char_width
        code = self._code_sample
        # Only stacked samples share the same outer edge. Ignore that inset
        # when deciding whether the side-by-side arrangement fits again.
        code_width = code.sizeHint().width() - code.contentsMargins().left()
        needed = max(terminal_width, code_width)
        stacked = width < 2 * needed + 2 * self._panes.spacing() + 1
        inset = self.preview.PADDING if stacked else 0
        if code.contentsMargins().left() != inset:
            code.setContentsMargins(inset, self.preview.PADDING, 0, 0)
        code_size = code.sizeHint()
        code.setMinimumSize(code_size)
        if stacked:
            content_height = self.preview.height() + code_size.height() + 2 * self._panes.spacing() + 1
        else:
            content_height = max(self.preview.height(), code_size.height())
        self._preview_body.setMinimumHeight(inner.top() + content_height + inner.bottom())
        direction = QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight
        if direction != self._panes.direction():
            self._panes.setDirection(direction)
            self._pane_rule.setMinimumSize(1, 1)
            self._pane_rule.setMaximumSize(QWIDGETSIZE_MAX if stacked else 1, 1 if stacked else QWIDGETSIZE_MAX)

    def families(self):
        return self.terminal.currentData(), self.editor.currentData(), self.interface.currentData()
