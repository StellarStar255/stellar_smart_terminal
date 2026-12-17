"""The new-release prompt, shared by manual checks and the status bar badge."""
from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QColor, QTextCursor, QTextDocument
from PyQt6.QtWidgets import (
    QApplication, QBoxLayout, QDialog, QHBoxLayout, QLabel, QPushButton,
    QTextBrowser, QVBoxLayout,
)

from i18n import t
from themes import THEMES, _rel_luminance, is_light


class _ReleaseNotes(QTextBrowser):
    def loadResource(self, kind, url):
        # Rendering a remote release must never load embedded files or images.
        return None


class UpdateDialog(QDialog):
    OPEN_PAGE = 2

    def __init__(self, parent, current, latest, notes, can_install):
        super().__init__(parent)
        self.setWindowTitle("Stellar Smart Terminal")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        theme = THEMES.get(getattr(parent, 'current_theme', None), THEMES['深蓝'])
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
        title = QLabel(t('update.title'))
        title.setObjectName('heading')
        summary.addWidget(title)
        version = QLabel(t('update.available', latest=latest, current=current).splitlines()[0])
        version.setTextFormat(Qt.TextFormat.PlainText)
        version.setWordWrap(True)
        version.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        summary.addWidget(version)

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
        QLabel, QTextBrowser, QPushButton {{ color: {theme['text']}; }}
        QLabel {{ background: transparent; border: none; padding: 0; }}
        #heading {{ font-size: 19px; font-weight: 700; }}
        #section {{ font-weight: 600; }}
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
