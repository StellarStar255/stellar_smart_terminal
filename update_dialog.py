"""Shared presentation and keyboard navigation for the software update flow."""
from html import escape

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QColor, QTextCursor, QTextDocument, QTextOption
from PyQt6.QtWidgets import (
    QApplication, QBoxLayout, QDialog, QHBoxLayout, QLabel, QPushButton, QCheckBox, QProgressBar,
    QTextBrowser, QVBoxLayout,
)

from i18n import t
from themes import THEMES, _rel_luminance, is_light


class _ReleaseNotes(QTextBrowser):
    def loadResource(self, kind, url):
        # Rendering a remote release must never load embedded files or images.
        return None


class _UpdateWindow(QDialog):
    def __init__(self, parent, heading, message):
        super().__init__(parent)
        self.setWindowTitle("Stellar Smart Terminal")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        theme = THEMES.get(getattr(parent, 'current_theme', None), THEMES['深蓝'])
        self.theme = theme
        self.setStyleSheet(_style(theme))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(0)
        header = QHBoxLayout()
        header.setSpacing(14)
        layout.addLayout(header)
        icon = self.windowIcon()
        if not icon.isNull():
            logo = QLabel()
            logo.setPixmap(icon.pixmap(QSize(52, 52), self.devicePixelRatioF()))
            header.addWidget(logo)
        summary = QVBoxLayout()
        summary.setSpacing(4)
        header.addLayout(summary, 1)
        title = QLabel(heading)
        title.setWordWrap(True)
        title.setObjectName('heading')
        summary.addWidget(title)
        version = QLabel(message)
        version.setVisible(bool(message))
        version.setTextFormat(Qt.TextFormat.PlainText)
        version.setWordWrap(True)
        version.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        summary.addWidget(version)

    def focusNextPrevChild(self, forward):
        # macOS can limit Tab to text fields. Keep every action reachable
        # without changing the system preference or other dialogs.
        order = getattr(self, '_tab_order', ())
        current = self.focusWidget()
        if current not in order:
            return super().focusNextPrevChild(forward)
        step = 1 if forward else -1
        target = order[(order.index(current) + step) % len(order)]
        reason = Qt.FocusReason.TabFocusReason if forward else Qt.FocusReason.BacktabFocusReason
        target.setFocus(reason)
        return True

    def _button(self, key, name):
        button = QPushButton(t(key), self)
        button.setObjectName(name)
        button.setAutoDefault(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button



class _PlanView(QTextBrowser):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Finish Qt's lazy table layout at the new viewport width so the
        # scrollbars don't retain the size of the previous, wider document.
        self.document().size()


class UpdatePlanDialog(_UpdateWindow):
    def __init__(self, parent, items, compatible_sessions):
        from session_ui import tr

        heading = tr('更新时的终端安排', 'Terminals during update', 'Terminaux pendant la mise à jour')
        note = tr('会话协议兼容。只有仍在运行的任务才能恢复。',
                  'Session protocol compatible. Only tasks still running can resume.',
                  'Protocole compatible. Seules les tâches encore actives pourront reprendre.')
        super().__init__(parent, heading, note if compatible_sessions else '')
        layout = self.layout()
        layout.addSpacing(16)
        theme = self.theme
        light = is_light(theme)
        groups = [
            ('stop', tr('将结束', 'Will stop', 'Arrêt'), '#ad3528' if light else '#ff9989'),
            ('reconnect', tr('更新后重连', 'Reconnect after update', 'Reconnexion après la mise à jour'),
             '#16704b' if light else '#75dcb0'),
            ('background', tr('保留在后台', 'Keep in background', 'Conserver en arrière-plan'),
             theme['accent_pressed'] if light else theme['accent_hover']),
        ]
        view = _PlanView()
        view.setAccessibleName(heading)
        view.setOpenLinks(False)
        view.setTabChangesFocus(True)
        view.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        sections = []
        for key, title, color in groups:
            rows = [item for item in items if item.action == key]
            if not rows:
                continue
            sections.append('<table width="100%" cellspacing="0" cellpadding="3">')
            padding = 14 if len(sections) > 1 else 2
            sections.append(f'<tr><td colspan="2" style="padding-top:{padding}px; color:{color}">'
                            f'<b>{title} · {len(rows)}</b></td></tr>')
            for item in rows:
                sections.append(f'<tr><td style="white-space:pre-wrap">{escape(item.title)}</td>'
                                f'<td align="right" style="color:{theme["text_dim"]}">'
                                f'{escape(item.detail)}</td></tr>')
            sections.append('</table>')
        view.setHtml(''.join(sections))
        layout.addWidget(view, 1)
        layout.addSpacing(18)
        footer = QHBoxLayout()
        footer.setSpacing(10)
        footer.addStretch()
        cancel = self._button('update.cancel', 'cancel')
        cancel.clicked.connect(self.reject)
        cancel.setDefault(True)
        cancel.setFocus()
        footer.addWidget(cancel)
        install = QPushButton(tr('确认更新', 'Update now', 'Mettre à jour'))
        install.setObjectName('primary')
        install.setCursor(Qt.CursorShape.PointingHandCursor)
        install.clicked.connect(self.accept)
        footer.addWidget(install)
        layout.addLayout(footer)
        self._tab_order = [cancel, install, view]
        self.ensurePolished()
        area = self.screen().availableGeometry()
        width = min(620, area.width() - 48)
        view.document().setTextWidth(width - 74)
        height = int(view.document().size().height()) + 24
        self.resize(width, min(height + layout.totalHeightForWidth(width) - view.sizeHint().height(),
                               640, area.height() - 64))


class UpdateDialog(_UpdateWindow):
    OPEN_PAGE = 2

    def __init__(self, parent, current, latest, notes, can_install):
        super().__init__(parent, t('update.title'),
                         t('update.available', latest=latest, current=current).splitlines()[0])
        layout = self.layout()
        area = self.screen().availableGeometry()
        width = min(540, area.width() - 48)
        # Our releases start with the product name and tag already shown above.
        # Keep the full Markdown available for Copy.
        heading, _, body = notes.partition('\n')
        display = body.strip() if heading.strip() == f'# Stellar Smart Terminal {latest}' else ''
        if notes:
            layout.addSpacing(18)
            bar = QHBoxLayout()
            layout.addLayout(bar)
            label = QLabel(t('notice.release_notes'))
            label.setObjectName('section')
            bar.addWidget(label)
            bar.addStretch()
            copy = self._button('explorer.copy', 'link')
            copy.clicked.connect(lambda: QApplication.clipboard().setText(notes))
            bar.addWidget(copy)
            layout.addSpacing(6)
            view = _ReleaseNotes()
            view.setAccessibleName(label.text())
            view.setOpenLinks(False)
            view.setTabChangesFocus(True)
            view.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse |
                                         Qt.TextInteractionFlag.TextSelectableByKeyboard)
            features = QTextDocument.MarkdownFeature
            view.document().setMarkdown(
                display or notes, features.MarkdownDialectGitHub | features.MarkdownNoHTML)
            view.moveCursor(QTextCursor.MoveOperation.Start)
            view.setMinimumHeight(70)
            layout.addWidget(view, 1)

        layout.addSpacing(20)
        footer = QHBoxLayout()
        footer.setSpacing(10)
        layout.addLayout(footer)
        page = self._button('update.open_page', 'link' if can_install else 'primary')
        page.clicked.connect(lambda: self.done(self.OPEN_PAGE))
        if can_install:
            footer.addWidget(page, 0, Qt.AlignmentFlag.AlignLeading)
        footer.addStretch()
        actions = QHBoxLayout()
        actions.setSpacing(10)
        footer.addLayout(actions)
        cancel = self._button('update.cancel', 'cancel')
        cancel.clicked.connect(self.reject)
        cancel.setDefault(True)
        cancel.setFocus()
        actions.addWidget(cancel)
        if can_install:
            install = self._button('update.download_install', 'primary')
            install.clicked.connect(self.accept)
            actions.addWidget(install)
        else:
            actions.addWidget(page)
        self._tab_order = [cancel, install, page] if can_install else [cancel, page]
        if notes:
            self._tab_order.extend([copy, view])
        self.ensurePolished()
        if footer.sizeHint().width() > width - 48:
            footer.setDirection(QBoxLayout.Direction.TopToBottom)
            if actions.sizeHint().width() > width - 48:
                actions.setDirection(QBoxLayout.Direction.TopToBottom)
        height = layout.totalHeightForWidth(width)
        if notes:
            view.document().setTextWidth(width - 90)
            content = int(view.document().size().height()) + 26
            height += min(260, max(80, content)) - view.sizeHint().height()
        self.resize(width, min(height, area.height() - 80))


class UpdateStatusDialog(_UpdateWindow):
    """A single action row for update results, progress and restart confirmation."""

    def __init__(self, parent, heading, message='', *, action=None, error='', reopen=None,
                 downloading=False):
        super().__init__(parent, heading, message)
        layout = self.layout()
        width = min(500, self.screen().availableGeometry().width() - 48)
        extras = []
        if error:
            layout.addSpacing(16)
            detail = QTextBrowser()
            detail.setAccessibleName(t('notice.details'))
            detail.setTabChangesFocus(True)
            detail.setPlainText(error)
            detail.document().setTextWidth(width - 90)
            detail.setFixedHeight(min(150, int(detail.document().size().height()) + 24))
            layout.addWidget(detail)
            copy = self._button('explorer.copy', 'link')
            copy.clicked.connect(lambda: QApplication.clipboard().setText(error))
            extras.extend([copy, detail])
        if reopen is not None:
            layout.addSpacing(16)
            self.reopen = QCheckBox(t('update.reopen_windows'))
            self.reopen.setChecked(reopen)
            layout.addWidget(self.reopen)
            extras.append(self.reopen)
        if downloading:
            self.setWindowModality(Qt.WindowModality.WindowModal)
            layout.addSpacing(16)
            row = QHBoxLayout()
            row.setSpacing(12)
            self.bar = QProgressBar()
            self.bar.setTextVisible(False)
            self.bar.setRange(0, 0)
            self.bar.setFixedHeight(8)
            self.percent = QLabel()
            row.addWidget(self.bar, 1)
            row.addWidget(self.percent)
            layout.addLayout(row)

        layout.addSpacing(20)
        footer = QHBoxLayout()
        footer.setSpacing(10)
        layout.addLayout(footer)
        if error:
            footer.addWidget(copy, 0, Qt.AlignmentFlag.AlignLeading)
        footer.addStretch()
        dismiss = self._button('update.cancel' if action or downloading else 'common.close',
                               'cancel' if action or downloading else 'primary')
        dismiss.clicked.connect(self.reject)
        dismiss.setDefault(True)
        dismiss.setFocus()
        footer.addWidget(dismiss)
        self._tab_order = [dismiss]
        if action:
            confirm = self._button(action, 'primary')
            confirm.clicked.connect(self.accept)
            footer.addWidget(confirm)
            self._tab_order.append(confirm)
        self._tab_order.extend(extras)
        self.ensurePolished()
        if footer.sizeHint().width() > width - 48:
            footer.setDirection(QBoxLayout.Direction.TopToBottom)
        self.resize(width, layout.totalHeightForWidth(width))

    def set_progress(self, done, total):
        if total > 0:
            value = min(99, int(done * 100 / total))
            self.bar.setRange(0, 100)
            self.bar.setValue(value)
            self.percent.setText(f'{value}%')
        else:
            self.bar.setRange(0, 0)
            self.percent.setText(f'{done / 1048576:.1f} MiB')


def _style(theme):
    light = is_light(theme)
    panel = theme['bg_medium'] if light else theme['bg_darkest']
    primary = theme['accent_pressed'] if light else theme['accent_hover']
    # Links and the primary button share one accent. Keep both readable
    # against the window and the button text, including muted dark themes.
    color = QColor(primary)
    if not light and _rel_luminance(*color.getRgbF()[:3]) < 0.24:
        color = color.lighter(135)
        primary = color.name()
    hover = (color.darker(112) if light else color.lighter(112)).name()
    ink = '#ffffff' if light else '#111118'
    return f"""
        QDialog {{ background: {theme['bg_dark']}; }}
        QLabel, QCheckBox, QTextBrowser, QPushButton {{ color: {theme['text']}; }}
        QLabel {{ background: transparent; border: none; padding: 0; }}
        #heading {{ font-size: 19px; font-weight: 700; }}
        #section {{ font-weight: 600; }}
        QProgressBar {{ background: {theme['bg_light']}; border: none; border-radius: 4px; }}
        QProgressBar::chunk {{ background: {primary}; border-radius: 4px; }}
        QCheckBox {{ background: transparent; spacing: 8px; }}
        QTextBrowser {{
            background: {panel}; border: 1px solid {theme['border']};
            border-radius: 9px; padding: 8px;
        }}
        QPushButton {{
            background: {theme['bg_light']}; border: 1px solid transparent;
            border-radius: 7px; padding: 7px 16px;
        }}
        QPushButton:hover {{ background: {theme['bg_hover']}; }}
        QPushButton#primary {{ background: {primary}; color: {ink}; font-weight: 600; }}
        QPushButton#primary:hover {{ background: {hover}; }}
        QPushButton#link {{ background: transparent; color: {primary}; padding: 3px 0; }}
        QPushButton#link:hover {{ text-decoration: underline; }}
        QPushButton:focus {{ border-color: {theme['text_dim']}; }}
    """
