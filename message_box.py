"""Application prompts. Keep Qt's native button roles, ordering and return codes."""
import logging
import math

from PyQt6 import sip
from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtGui import QTextOption
from PyQt6.QtWidgets import (QApplication, QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QMessageBox,
                             QPlainTextEdit, QPushButton, QTextBrowser, QTextEdit, QToolButton)
from i18n import t

B = QMessageBox.StandardButton


class MessageBox(QMessageBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        if hasattr(self, 'setOption'):
            self.setOption(self.Option.DontUseNativeDialog)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse |
                                     Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.task_html = ''
        self.details_label = t("notice.details")
        self._prepared = False
        self._details = ''
        self._paths = None
        self._path_view = None
        self._heading = ''
        self._subject = ''
        self._danger = None
        self._labels = {}
        # Drop parent-owned modal prompts after callers have read clickedButton().
        self.finished.connect(self.deleteLater)

    def setCheckBox(self, checkbox):
        self._checkbox = checkbox
        super().setCheckBox(checkbox)

    def setWindowTitle(self, title):
        # macOS does not display the window title of a message box.
        self._heading = title
        super().setWindowTitle(title)

    def setDetailedText(self, text):
        self._details = text

    def detailedText(self):
        return self._details

    def action(self, label, *, danger=False, button=B.Yes):
        self._labels[button] = label
        if self.button(button):
            self.button(button).setText(label)
        if danger:
            self._danger = button

    def eventFilter(self, obj, event):
        # macOS can omit buttons from Qt's keyboard traversal. Follow the
        # displayed order without changing the system's Tab preference.
        # Cocoa also marks ordinary arrow keys with KeypadModifier.
        if (event.type() == QEvent.Type.KeyPress and isinstance(obj, QPushButton)
                and obj.hasFocus() and not (event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier)
                and event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right)):
            step = 1 if event.key() == Qt.Key.Key_Right else -1
            neighbors = [b for b in self.buttons() if b.isVisible() and b.isEnabled()
                         and (b.x() - obj.x()) * step > 0]
            if neighbors:
                min(neighbors, key=lambda b: abs(b.x() - obj.x())).setFocus(Qt.FocusReason.TabFocusReason)
                return True
        # A queued Qt translator change can arrive just after opening a prompt.
        # Our button text describes the action, so don't reset it to Qt's Yes/No.
        if event.type() == QEvent.Type.LanguageChange and isinstance(obj, QDialogButtonBox):
            return True
        return super().eventFilter(obj, event)

    def _prepare(self):
        self._prepared = True
        body = '\n\n'.join(filter(None, (self.text(), self.informativeText())))
        title = self._heading or t('msg.hint')
        if not self.styleSheet():
            parent = self.parentWidget()
            while parent and not hasattr(parent, 'current_theme'):
                parent = parent.parentWidget()
            if parent and hasattr(parent, '_message_box_qss'):
                theme = getattr(parent, 'THEMES', {}).get(parent.current_theme)
                if theme:
                    self.setStyleSheet(parent._message_box_qss(theme))
        if body == title:
            body = ''
        # Dynamic captions (e.g. SSH aliases) may have no line breaks. Keep
        # the complete text selectable without forcing the dialog off screen.
        if len(title) > 100 or title.count('\n') > 1 or any(len(word) > 36 for word in title.split()):
            body = '\n\n'.join(filter(None, (title, body)))
            title = t('msg.hint')
            # Qt also measures the native caption on Windows and Linux
            # when a LayoutRequest follows expanding the details panel.
            super().setWindowTitle(title)
        self.setText(title)
        icon = self.icon()
        if icon != self.Icon.NoIcon:
            self.setIconPixmap(self.iconPixmap().scaledToWidth(32, Qt.TransformationMode.SmoothTransformation))
        labels = {B.Cancel: 'paste.btn_cancel', B.No: 'paste.btn_cancel',
                  B.Discard: 'git.menu_discard', B.Save: 'explorer.save',
                  B.Retry: 'notice.retry', B.Close: 'common.close', B.Open: 'explorer.open',
                  B.Ok: 'common.close'}
        self.findChild(QDialogButtonBox).installEventFilter(self)
        for button in self.buttons():
            button.installEventFilter(self)
            kind = self.standardButton(button)
            if kind in self._labels:
                button.setText(self._labels[kind])
            elif kind in labels:
                button.setText(t(labels[kind]))
            if (kind == self._danger or button.property('danger')
                    or self.buttonRole(button) == self.ButtonRole.DestructiveRole):
                button.setProperty('danger', True)
                button.style().polish(button)
            # Qt may retain the size of the original standard caption after
            # translation (e.g. Discard becomes Discard Changes).
            button.ensurePolished()
            button.setMinimumWidth(max(button.minimumWidth(), button.minimumSizeHint().width()))
        if not self.defaultButton():
            for kind in (B.Cancel, B.No, B.Ok, B.Close):
                if self.button(kind):
                    self.setDefaultButton(kind)
                    break
        if not self.escapeButton():
            for kind in (B.Cancel, B.No, B.Close, B.Ok):
                if self.button(kind):
                    self.setEscapeButton(kind)
                    break
        self._content(body, icon)

    def _path_preview(self, width):
        frame = QFrame(self)
        frame.setObjectName('pathPreview')
        frame.setFixedWidth(width)
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(10, 6, 6, 6)
        layout.setSpacing(6)
        paths = QTextEdit(frame)
        paths.setReadOnly(True)
        paths.setTabChangesFocus(True)
        paths.setAccessibleName(self.details_label)
        paths.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        text = '\n'.join(self._paths)
        paths.document().setDocumentMargin(0)
        copy = QToolButton(frame)
        copy.setText(t('explorer.copy'))
        copy.clicked.connect(lambda: QApplication.clipboard().setText(text))
        layout.addWidget(paths, 1)
        layout.addWidget(copy, 0, Qt.AlignmentFlag.AlignTop)
        paths.ensurePolished()
        copy.ensurePolished()
        paths.setPlainText(text)
        paths.setFixedHeight(5 * max(paths.fontMetrics().lineSpacing(), paths.fontMetrics().height()) + 4)
        self._path_view = paths, copy
        return frame

    def _content(self, body, icon):
        long = len(body) > 450 or body.count('\n') > 7 or any(len(w) > 52 for w in body.split())
        if (long and icon in (self.Icon.Warning, self.Icon.Critical) and not self._details
                and self.standardButtons() == B.Ok and len(self.buttons()) == 1):
            self._details = body
            preview = '\n'.join(body.strip().splitlines()[:4])[:220].rstrip()
            body = preview + ('…' if len(preview) < len(body.strip()) else '')
            long = any(len(w) > 52 for w in body.split())
        if self._subject:
            # Dynamic host names stay plain text, including markup-like aliases.
            subject = self.fontMetrics().elidedText(self._subject, Qt.TextElideMode.ElideMiddle, 315)
            body = subject + '\n\n' + body
        self.setInformativeText('' if long else body)
        if self._subject:
            label = self.findChild(QLabel, 'qt_msgbox_informativelabel')
            if label:
                from html import escape
                label.setToolTip(f"<qt>{escape(self._subject)}</qt>")
                label.setMinimumWidth(min(340, int(self.screen().availableGeometry().width() * .6)))
        if not (long or self.task_html or self._details or self._paths):
            return
        grid = self.layout()
        buttons = self.findChild(QDialogButtonBox)
        row, col, _, span = grid.getItemPosition(grid.indexOf(buttons))
        grid.removeWidget(buttons)
        width = min(460, int(self.screen().availableGeometry().width() * .68))
        view = None
        if long or self.task_html:
            view = QTextBrowser(self)
            view.setOpenLinks(False)
            view.setMinimumWidth(width)
            if self.task_html:
                if long:
                    from html import escape
                    view.setHtml('<p>' + escape(body).replace('\n', '<br>') + '</p>' + self.task_html)
                else:
                    view.setHtml(self.task_html)
            else:
                view.setPlainText(body)
            view.document().setTextWidth(width - 24)
            body_height = min(230, int(view.document().size().height()) + 14)
            view.setFixedHeight(body_height)
            grid.addWidget(view, row, 0, 1, grid.columnCount())
            row += 1
        if self._paths:
            grid.addWidget(self._path_preview(width), row, col, 1, span)
            row += 1
        if self._details:
            toggle = QPushButton(self.details_label, self)
            toggle.setCheckable(True)
            toggle.setAutoDefault(False)
            copy = QPushButton(t('explorer.copy'), self)
            copy.setAutoDefault(False)
            copy.clicked.connect(lambda: QApplication.clipboard().setText(self._details))
            panel = QPlainTextEdit(self)
            panel.setReadOnly(True)
            panel.setPlainText(self._details)
            panel.setMinimumWidth(width)
            panel.setFixedHeight(160)
            panel.hide()
            copy.hide()

            def expand(on):
                # Reserve the title bar and actions first. Both text panes
                # scroll independently when a small display cannot fit them.
                if view is not None:
                    view.setFixedHeight(body_height)
                panel.setFixedHeight(160)
                panel.setVisible(on)
                copy.setVisible(on)
                if on:
                    grid.activate()
                    available = self.screen().availableGeometry().height() - 48
                    required = max(grid.totalHeightForWidth(self.width()), grid.minimumSize().height())
                    excess = max(0, required - available)
                    if view is not None:
                        shrink = min(max(0, body_height - 64), (excess + 1) // 2)
                        view.setFixedHeight(body_height - shrink)
                        excess -= shrink
                    panel.setFixedHeight(max(60, 160 - excess))
                self._fit_content()
            toggle.toggled.connect(expand)
            if self._subject:
                def label_toggle(on):
                    toggle.setText(('▾  ' if on else '▸  ') + self.details_label)
                label_toggle(False)
                toggle.toggled.connect(label_toggle)
                toggle.setStyleSheet("QPushButton { background: transparent; border: none; padding: 5px 2px; }"
                                     "QPushButton:hover, QPushButton:focus { text-decoration: underline; }")
                panel.setMinimumWidth(0)
                grid.addWidget(copy, row, 0, 1, grid.columnCount(), Qt.AlignmentFlag.AlignRight)
                grid.addWidget(panel, row + 1, 0, 1, grid.columnCount())
                # Keep the standard button box directly in QMessageBox's grid.
                # Reserve both widths since these controls share the last row.
                toggle.ensurePolished()
                needed = toggle.sizeHint().width() + buttons.sizeHint().width() + 16
                if label and needed <= self.screen().availableGeometry().width() - 120:
                    label.setMinimumWidth(max(label.minimumWidth(), needed))
                grid.addWidget(toggle, row + 2, 0, 1, grid.columnCount(), Qt.AlignmentFlag.AlignLeft)
                if not label or needed > label.minimumWidth():
                    row += 1
                grid.addWidget(buttons, row + 2, 0, 1, grid.columnCount(), Qt.AlignmentFlag.AlignRight)
                return
            grid.setRowMinimumHeight(row, toggle.sizeHint().height() + 8)
            grid.addWidget(toggle, row, 0, 1, grid.columnCount(), Qt.AlignmentFlag.AlignLeft)
            grid.addWidget(copy, row, 0, 1, grid.columnCount(), Qt.AlignmentFlag.AlignRight)
            grid.addWidget(panel, row + 1, 0, 1, grid.columnCount())
            row += 2
        grid.addWidget(buttons, row, col, 1, span)

    def _fit_content(self):
        # QMessageBox locks its initial size before our extra rows are laid out.
        # A wrapped QLabel needs heightForWidth, not the unwrapped size hint.
        layout = self.layout()
        if layout is None or self.screen() is None:
            return
        layout.activate()
        width = max(min(430, self.screen().availableGeometry().width() - 40),
                    layout.sizeHint().width(), self.minimumSizeHint().width())
        height = max(layout.totalHeightForWidth(width), layout.minimumSize().height())
        self.setFixedSize(width, height if height > 0 else layout.sizeHint().height())
        if self._path_view:
            # The final width depends on the translated Copy button, screen
            # scale and native dialog margins. Measure after Qt lays them out.
            paths, copy = self._path_view
            paths.parentWidget().layout().activate()
            content = math.ceil(paths.document().size().height())
            limit = 5 * max(paths.fontMetrics().lineSpacing(), paths.fontMetrics().height())
            paths.setFixedHeight(max(24, copy.height(), min(limit, content) + 4))
            paths.setViewportMargins(0, max(0, (paths.height() - content) // 2), 0, 0)
            paths.parentWidget().layout().activate()
            layout.activate()
            self.setFixedHeight(max(layout.totalHeightForWidth(width), layout.minimumSize().height()))
        # Expanding details keeps the top-left fixed, even near a screen edge.
        area = self.screen().availableGeometry()
        frame = self.frameGeometry()
        if not area.contains(frame):
            self.move(max(area.left(), min(frame.left(), area.right() - frame.width() + 1)),
                      max(area.top(), min(frame.top(), area.bottom() - frame.height() + 1)))

    def setVisible(self, visible):
        # Exceptions escaping a Python override invoked by Qt can terminate
        # the process. A styling failure must still leave a usable prompt.
        if visible and not self._prepared:
            original = self.text(), self.informativeText()
            try:
                self._prepare()
            except (AttributeError, RuntimeError, TypeError, ValueError):
                logging.getLogger(__name__).exception("Could not style message box")
                if not sip.isdeleted(self):
                    self.setText(original[0])
                    self.setInformativeText(original[1])
        if sip.isdeleted(self):
            return
        super().setVisible(visible)
        if visible and not sip.isdeleted(self):
            try:
                self._fit_content()
            except (AttributeError, RuntimeError, TypeError, ValueError):
                logging.getLogger(__name__).exception("Could not resize message box")

    @classmethod
    def _ask(cls, icon, parent, title, text, buttons=B.Ok, default=B.NoButton, *,
             action=None, danger=False, negative=None, details='', paths=None,
             subject=''):
        box = cls(parent)
        box.setWindowTitle(title)
        box._paths = paths
        box._subject = subject
        box.setIcon(cls.Icon.NoIcon if paths else icon)
        box.setText(text)
        box.setStandardButtons(buttons)
        if default:
            box.setDefaultButton(default)
        if action:
            target = B.Yes if buttons & B.Yes else B.Retry if buttons & B.Retry else B.Open
            box.action(action, danger=danger, button=target)
        if negative:
            box.action(negative, danger=True, button=B.No)
        if details:
            box.setDetailedText(details)
        return B(box.exec())

    @classmethod
    def question(cls, parent, title, text, buttons=B.Yes | B.No, *args, **kwargs):
        return cls._ask(cls.Icon.Question, parent, title, text, buttons, *args, **kwargs)

    @classmethod
    def warning(cls, *args, **kwargs):
        return cls._ask(cls.Icon.Warning, *args, **kwargs)

    @classmethod
    def critical(cls, *args, **kwargs):
        return cls._ask(cls.Icon.Critical, *args, **kwargs)

    @classmethod
    def information(cls, *args, **kwargs):
        return cls._ask(cls.Icon.Information, *args, **kwargs)


def notify(parent, message):
    """Short, non-modal success feedback, including inside a modal editor."""
    window = parent.window()
    bar = getattr(window, 'statusbar', None)
    if bar is not None:
        bar.showMessage(message, 4500)
        return
    label = QLabel(window)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(message)
    label.setWordWrap(True)
    label.setMaximumWidth(max(120, window.width() - 32))
    label.setStyleSheet('background: palette(highlight); color: palette(highlighted-text);'
                        'padding: 8px 14px; border-radius: 6px;')
    label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    label.adjustSize()
    label.move((window.width() - label.width()) // 2, max(0, window.height() - label.height() - 18))
    label.show()
    QTimer.singleShot(4500, label.deleteLater)
