"""Preview pane geometry without touching live shells."""
import json
from pathlib import Path

from PyQt6.QtCore import QEvent, QRectF, QSize, Qt
from PyQt6.QtGui import QIcon, QPainter, QPalette, QPixmap
from PyQt6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QInputDialog, QLabel,
                             QListWidget, QListWidgetItem, QMessageBox, QPushButton,
                             QTabWidget, QVBoxLayout, QWidget)

import app_config
import layout_undo
import pane_layout as panes
from i18n import t
from utils import atomic_write_json


def diagram(widget, node, width=56, height=36, existing=64):
    image = QPixmap(width*2, height*2)
    image.setDevicePixelRatio(2)
    image.fill(Qt.GlobalColor.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    colors = widget.palette()
    number = 0

    def draw(rect, branch):
        nonlocal number
        if branch is None:
            number += 1
            color = colors.color(QPalette.ColorRole.Highlight if number <= existing
                                 else QPalette.ColorRole.Link)
            p.setPen(color)
            color.setAlpha(95 if number <= existing else 38)
            p.setBrush(color)
            if min(rect.width(), rect.height()) > 4:
                p.drawRoundedRect(rect.adjusted(1.5, 1.5, -1.5, -1.5), 2, 2)
            if width > 150 and min(rect.width(), rect.height()) > 30:
                p.setPen(colors.color(QPalette.ColorRole.WindowText))
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, str(number) if number <= existing else '+')
            return
        weights = [max(1, v) for v in branch['sizes']]
        offset = 0
        for child, size in zip(branch['children'], weights):
            ratio = size / sum(weights)
            part = QRectF(rect)
            if branch['vertical']:
                part.setHeight(rect.height()*ratio)
                part.translate(0, rect.height()*offset)
            else:
                part.setWidth(rect.width()*ratio)
                part.translate(rect.width()*offset, 0)
            draw(part, child)
            offset += ratio

    try:
        draw(QRectF(0, 0, width, height), node)
    finally:
        p.end()
    return image


def catalog():
    saved = app_config.read_config().get(panes.TEMPLATES)
    return saved if isinstance(saved, dict) else {}


def manage(action, name='', value=None):
    """Apply one edit to the latest saved order under the config lock."""
    changed = False

    def update(config):
        nonlocal changed
        saved = config.get(panes.TEMPLATES, {})
        if not isinstance(saved, dict):
            return False
        keys = list(saved)
        if action == 'import':
            for title, data in value.items():
                candidate = title
                suffix = 2
                while candidate in saved:
                    candidate = f'{title} ({suffix})'
                    suffix += 1
                saved[candidate] = data
        elif name not in saved:
            return False
        elif action in ('rename', 'copy'):
            if not value or value in saved:
                return False
            if action == 'rename':
                keys[keys.index(name)] = value
            else:
                keys.insert(keys.index(name)+1, value)
            saved[value] = saved[name]
        elif action in ('up', 'down'):
            i = keys.index(name)
            j = i + (-1 if action == 'up' else 1)
            if not 0 <= j < len(keys):
                return False
            keys[i], keys[j] = keys[j], keys[i]
        else:
            return False
        changed = True
        config[panes.TEMPLATES] = saved if action == 'import' else {k: saved[k] for k in keys}
        return True
    return app_config.update_config_with(update, description='edit pane templates') and changed


def geometry_only(saved):
    def clean(node):
        if node is not None:
            return dict(vertical=node['vertical'], sizes=node['sizes'],
                        children=[clean(c) for c in node['children']])
    if not isinstance(saved, dict) or not saved or any(
            not isinstance(k, str) or not k.strip() or not panes.slots(v) for k, v in saved.items()):
        raise ValueError
    return {k: clean(v) for k, v in saved.items()}


def transfer(path, importing):
    if importing:
        with Path(path).open('rb') as stream:
            raw = stream.read(1048577)
        if len(raw) > 1048576:
            raise ValueError
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('format') != 'pane-layouts-v1':
            raise ValueError
        return manage('import', value=geometry_only(data.get('templates')))
    return atomic_write_json(Path(path), dict(format='pane-layouts-v1', templates=geometry_only(catalog())))


class Gallery(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.host = window
        self.setWindowTitle(t('pane.layouts'))
        self.result_action = None
        box = QVBoxLayout(self)
        tabs = QTabWidget()
        box.addWidget(tabs)
        page = QWidget()
        tabs.addTab(page, t('pane.layouts'))
        body = QVBoxLayout(page)
        row = QHBoxLayout()
        body.addLayout(row)
        self.listing = QListWidget()
        self.listing.setIconSize(QSize(56, 36))
        self.listing.setSpacing(3)
        self.listing.setMinimumSize(245, 260)
        self.listing.setMouseTracking(True)
        self.listing.viewport().installEventFilter(self)
        row.addWidget(self.listing)
        preview = QVBoxLayout()
        row.addLayout(preview)
        self.picture, self.info = QLabel(), QLabel()
        for label in (self.picture, self.info):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            preview.addWidget(label)
        self.listing.currentItemChanged.connect(self.select)
        self.listing.itemEntered.connect(self.preview)
        self.listing.itemClicked.connect(self.preview)
        self.listing.itemDoubleClicked.connect(lambda item: self.choose(item.data(Qt.ItemDataRole.UserRole)))
        controls = QHBoxLayout()
        body.addLayout(controls)
        self.buttons = {}
        for op, label in [('rename', t('remote.rename')), ('copy', t('remote.copy')),
                          ('up', '↑'), ('down', '↓'), ('delete', t('preset.delete')),
                          ('import', t('pane.import')), ('export', t('history.export'))]:
            button = self.buttons[op] = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(lambda _, key=op: self.edit(key))
            controls.addWidget(button)
        bottom = QHBoxLayout()
        body.addLayout(bottom)
        settings = QPushButton(t('shortcuts.col_shortcut')+'…')
        settings.clicked.connect(lambda: self.choose('settings'))
        bottom.addWidget(settings)
        bottom.addStretch()
        apply = QPushButton(t('toolbar_mgr.apply'))
        apply.clicked.connect(lambda: self.choose(self.listing.currentRow()))
        apply.setDefault(True)
        tabs.currentChanged.connect(lambda index: apply.setDefault(index == 0))
        bottom.addWidget(apply)
        self.populate()
        history = QWidget()
        tabs.addTab(history, t('shortcuts.act.history'))
        stack = QVBoxLayout(history)
        log = QListWidget()
        log.setIconSize(QSize(128, 36))
        stack.addWidget(log)
        actions = QHBoxLayout()
        stack.addLayout(actions)
        for key, entries in zip(('undo', 'redo'), layout_undo.stacks()):
            for entry in reversed(entries):
                before, after, title = entry.preview
                image = QPixmap(256, 72)
                image.setDevicePixelRatio(2)
                image.fill(Qt.GlobalColor.transparent)
                painter = QPainter(image)
                painter.drawPixmap(0, 0, diagram(self, after))
                painter.drawPixmap(72, 0, diagram(self, before))
                painter.setPen(self.palette().windowText().color())
                painter.drawText(57, 23, '→')
                painter.end()
                QListWidgetItem(QIcon(image), t('pane.'+key)+' · '+title, log)
            button = QPushButton(t('pane.'+key))
            button.setEnabled(bool(entries) and window in entries[-1].after)
            button.clicked.connect(lambda _, k=key: self.choose(k))
            actions.addWidget(button)
        if not log.count():
            log.addItem(t('pane.no_history'))

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Leave and obj is self.listing.viewport():
            item = self.listing.currentItem()
            if item:
                self.preview(item)
        return super().eventFilter(obj, event)

    def populate(self, focus=None):
        self.listing.clear()
        w = self.host
        self.count = len(w.tab_terminals.get(w.tab_widget.currentIndex(), []))
        current = panes.snapshot(w.tab_widget.currentWidget())
        self.rows = [(None, panes.label(k), panes.preset(k, self.count)) for k in panes.PRESETS]
        self.rows.extend((k, k, v) for k, v in catalog().items() if panes.slots(v))
        selected = 0
        for i, (name, title, data) in enumerate(self.rows):
            match = panes.equivalent(current, panes.expanded(data, self.count))
            if (focus and name == focus) or (not focus and match):
                selected = i
            rank = i - len(panes.PRESETS) + 1
            prefix = f'{rank}. ' if name else ''
            item = QListWidgetItem(QIcon(diagram(self, panes.expanded(data, self.count))),
                                   ('✓ ' if match else '') + prefix + title)
            item.setData(Qt.ItemDataRole.UserRole, i)
            self.listing.addItem(item)
        self.listing.setCurrentRow(selected)

    def select(self, item):
        if not item:
            return
        i = self.listing.row(item)
        for key, button in self.buttons.items():
            enabled = bool(self.rows[i][0])
            if key == 'up':
                enabled = i > len(panes.PRESETS)
            elif key == 'down':
                enabled = enabled and i < len(self.rows)-1
            elif key in ('import', 'export'):
                enabled = key == 'import' or len(self.rows) > len(panes.PRESETS)
            button.setEnabled(enabled)
        self.preview(item)

    def preview(self, item):
        _, title, data = self.rows[self.listing.row(item)]
        node = panes.expanded(data, self.count)
        self.picture.setPixmap(diagram(self, node, 296, 184, self.count))
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setText(title[:28]+'\n'+t('pane.extra').format(n=panes.slots(node)-self.count))

    def edit(self, op):
        name = self.rows[self.listing.currentRow()][0]
        try:
            if op in ('export', 'import'):
                picker = QFileDialog.getOpenFileName if op == 'import' else QFileDialog.getSaveFileName
                path, _ = picker(self, self.buttons[op].text(), '', 'JSON (*.json)')
                if not path:
                    return
                ok = transfer(path, op == 'import')
            elif op == 'delete':
                panes.edit(self.host, name)
                ok = True
            elif op in ('rename', 'copy'):
                value, accepted = QInputDialog.getText(self, self.buttons[op].text(),
                                                       t('preset.name_label'), text=name)
                if not accepted or not value.strip():
                    return
                value = value.strip()
                if op == 'rename' and value == name:
                    return
                if value in catalog():
                    QMessageBox.warning(self, self.windowTitle(), t('remote.rename_exists').format(name=value))
                    return
                ok = manage(op, name, value)
                name = value
            else:
                ok = manage(op, name)
            if not ok:
                QMessageBox.warning(self, self.windowTitle(), t('status.config_save_failed'))
            self.populate(name)
        except (OSError, ValueError, RecursionError):
            QMessageBox.warning(self, self.windowTitle(), t('layout.invalid'))

    def choose(self, action):
        self.result_action = action
        self.accept()


def show(window):
    dialog = Gallery(window)
    try:
        if dialog.exec():
            action = dialog.result_action
            if action == 'settings':
                window._show_shortcut_settings()
            elif action in ('undo', 'redo'):
                panes.operate(window, action)
            elif isinstance(action, int) and action >= 0:
                panes.apply(window, dialog.rows[action][2])
    finally:
        dialog.deleteLater()
