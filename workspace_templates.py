"""Machine-local templates. Capture layout only, never infer commands from sessions."""
from copy import deepcopy
import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (QDialog, QFileDialog, QInputDialog, QPushButton, QHBoxLayout,
                             QTreeWidget, QTreeWidgetItem, QCheckBox, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
                             QMessageBox, QScrollArea, QVBoxLayout, QWidget)

import app_config
import tab_layout
from dialogs import confirm_preset_run
from i18n import t

KEY = 'workspace_templates'


def templates():
    value = app_config.read_config().get(KEY, {})
    return value if isinstance(value, dict) else {}


def valid(data):
    def string(value):
        return isinstance(value, str) and '\x00' not in value

    def node(value, depth):
        nonlocal remaining
        if not isinstance(value, dict) or depth > 64:
            return False
        if 'children' not in value:
            remaining -= 1
            command = value.get('command', '')
            return (remaining >= 0 and string(value.get('cwd')) and os.path.isabs(value['cwd'])
                    and string(value.get('label')) and type(value.get('active')) is bool
                    and string(command) and len(command.splitlines()) <= 1
                    and '\n' not in command and '\r' not in command)
        children = value['children']
        sizes = value.get('sizes')
        return (isinstance(children, list) and 1 <= len(children) <= 64
                and isinstance(sizes, list) and len(children) == len(sizes)
                and all(type(n) is int and 0 <= n <= 16777215 for n in sizes)
                and type(value.get('vertical')) is bool
                and all(node(child, depth + 1) for child in children))

    remaining = 64
    if not isinstance(data, dict) or not isinstance(data.get('tabs'), list):
        return False
    tabs = data['tabs']
    return (type(data.get('current')) is int and 0 <= data['current'] < len(tabs) <= 64
            and all(isinstance(tab, dict) and string(tab.get('name'))
                    and node(tab.get('tree'), 0) and 'children' in tab['tree'] for tab in tabs))


def store(window, name, data, *, previous=None):
    def mutate(config):
        saved = config.setdefault(KEY, {})
        if data is None:
            saved.pop(name, None)
        else:
            if previous and previous != name:
                saved.pop(previous, None)
            saved[name] = data

    if not app_config.update_config_with(mutate, description='workspace templates'):
        QMessageBox.warning(window, t('msg.save_failed'), t('status.config_save_failed'))
        return False
    return True


def confirm(window, title, name):
    box = QMessageBox(window)
    box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setWindowTitle(t('layout.templates'))
    box.setText(f"{title} — {name}?")
    buttons = QMessageBox.StandardButton
    box.setStandardButtons(buttons.Yes | buttons.Cancel)
    box.setDefaultButton(buttons.Cancel)
    return box.exec() == buttons.Yes


def save(window):
    tabs = [tab_layout.capture_tab(window, i) for i in range(window.tab_widget.count())]
    edit_template(window, '', dict(tabs=tabs, current=window.tab_widget.currentIndex()))


def edit_template(window, original, snapshot):
    data = deepcopy(snapshot)
    tabs = data['tabs']
    if not valid(data):
        QMessageBox.warning(window, t('layout.templates'), t('layout.invalid'))
        return
    dialog = QDialog(window)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.setWindowTitle(t('layout.templates' if original else 'layout.save'))
    dialog.resize(650, 420)
    layout = QVBoxLayout(dialog)
    name = QLineEdit()
    name.setMaxLength(100)
    name.setText(original)
    name.setPlaceholderText(t('preset.name_label'))
    layout.addWidget(name)
    layout.addWidget(QLabel(t('layout.command')))
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    content = QWidget()
    form = QFormLayout(content)
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
    fields = []
    for tab in tabs:
        for i, pane in enumerate(tab_layout.leaves(tab['tree']), 1):
            label = QLabel(f"{tab['name']}  ›  {pane['label'] or i}    {pane['cwd']}")
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            field = QLineEdit(pane.get('command', ''))
            browse = QPushButton(t('dir.browse'))
            prefix = f"{tab['name']}  ›  {pane['label'] or i}    "

            def change_path(_, target=pane, title=label, heading=prefix):
                directory = QFileDialog.getExistingDirectory(dialog, t('dir.browse'), target['cwd'])
                if directory:
                    target['cwd'] = directory
                    title.setText(heading + directory)

            browse.clicked.connect(change_path)
            row = QHBoxLayout()
            row.addWidget(field, 1)
            row.addWidget(browse)
            fields.append((pane, field))
            form.addRow(label, row)
    scroll.setWidget(content)
    layout.addWidget(scroll)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
    layout.addWidget(buttons)
    buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(bool(original))
    name.textChanged.connect(lambda s: buttons.button(QDialogButtonBox.StandardButton.Save)
                             .setEnabled(bool(s.strip())))
    buttons.rejected.connect(dialog.reject)

    def submit():
        key = name.text().strip()
        if not key or (key != original and key in templates() and not confirm(dialog, t('paste.btn_overwrite'), key)):
            return
        for pane, field in fields:
            pane['command'] = field.text().strip()
        if not valid(data):
            QMessageBox.warning(dialog, t('layout.templates'), t('layout.invalid'))
            return
        if store(dialog, key, data, previous=original):
            dialog.accept()

    buttons.accepted.connect(submit)
    dialog.exec()


def launch(window, name, data, *, new_window=False):
    if not valid(data):
        QMessageBox.warning(window, t('layout.templates'), t('layout.invalid'))
        return
    tabs = data['tabs']
    if not tab_layout.available(window, tabs):
        return
    commands = [f"{tab['name']}  ›  {pane['cwd']}\n{pane['command']}" for tab in tabs
                for pane in tab_layout.leaves(tab['tree']) if pane.get('command')]
    if commands and not confirm_preset_run(window, dict(name=name, confirm_before_run=True), commands):
        return
    if new_window:
        window = window._open_new_window(empty=True)
        if window is None:
            return
    opened = []
    for tab in tabs:
        index = tab_layout.open_tab(window, tab)
        opened.append((index, window.active_terminal))
    index, term = opened[data['current']]
    window.tab_widget.setCurrentIndex(index)
    window.active_terminal = term
    term.setFocus()


def remove(window, name):
    if confirm(window, t('preset.delete'), name):
        store(window, name, None)


def fill(menu, window):
    menu.clear()
    action = menu.addAction(t('layout.save'))
    action.setEnabled(window.tab_widget.count() > 0)
    action.triggered.connect(lambda: save(window))
    saved = templates()
    if saved:
        menu.addSeparator()
        for name, data in saved.items():
            group = menu.addMenu(name.replace('&', '&&'))
            if valid(data):
                group.addAction(t('layout.preview')).triggered.connect(
                    lambda _, n=name, d=data: preview(window, n, d))
                group.addAction(t('git.proxy_edit_btn')).triggered.connect(
                    lambda _, n=name, d=data: edit_template(window, n, d))
                for copy in (False, True):
                    title = t('explorer.copy' if copy else 'explorer.rename')
                    group.addAction(title).triggered.connect(
                        lambda _, n=name, d=data, c=copy: rename(window, n, d, c))
            else:
                group.addAction(t('layout.invalid')).setEnabled(False)
            group.addAction(t('preset.delete')).triggered.connect(lambda _, n=name: remove(window, n))


def rename(window, name, data, copy):
    title = t('explorer.copy' if copy else 'explorer.rename')
    key, ok = QInputDialog.getText(window, title, t('preset.name_label'), text=name)
    key = key.strip()
    if not ok or not key or key == name:
        return
    if key in templates() and not confirm(window, t('paste.btn_overwrite'), key):
        return
    store(window, key, data, previous=None if copy else name)


def preview(window, name, snapshot):
    data = deepcopy(snapshot)
    dialog = QDialog(window)
    dialog.setWindowTitle(f"{t('layout.preview')} — {name}")
    dialog.resize(730, 440)
    layout = QVBoxLayout(dialog)
    tree = QTreeWidget()
    tree.setHeaderHidden(True)
    tree.setColumnCount(2)
    tree.setColumnWidth(0, 235)
    layout.addWidget(tree)
    paths = []
    changed = False

    def append(parent, node, index):
        if 'children' in node:
            if len(node['children']) > 1:
                title = t('layout.vertical' if node['vertical'] else 'layout.horizontal')
                parent = QTreeWidgetItem(parent, [title])
            for i, child in enumerate(node['children'], 1):
                append(parent, child, i)
        else:
            item = QTreeWidgetItem(parent, [node['label'] or str(index), node['cwd']])
            paths.append((item, node))

    for tab in data['tabs']:
        append(QTreeWidgetItem(tree, [tab['name']]), tab['tree'], 1)
    tree.expandAll()
    controls = QHBoxLayout()
    browse = QPushButton(t('dir.browse'))
    controls.addWidget(browse)
    persist = QCheckBox(t('layout.persist'))
    persist.setEnabled(False)
    controls.addWidget(persist)
    controls.addStretch()
    fresh = QCheckBox(t('dir.open_new_window'))
    controls.addWidget(fresh)
    layout.addLayout(controls)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Open | QDialogButtonBox.StandardButton.Cancel)
    layout.addWidget(buttons)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)

    def selected():
        return next((node for item, node in paths if item is tree.currentItem()), None)

    def refresh():
        missing = []
        for item, node in paths:
            valid_path = os.path.isdir(node['cwd'])
            if not valid_path:
                missing.append(item)
            item.setText(1, ('' if valid_path else '⚠  ') + node['cwd'])
            item.setToolTip(1, node['cwd'])
        buttons.button(QDialogButtonBox.StandardButton.Open).setEnabled(not missing)
        if missing:
            tree.setCurrentItem(missing[0])
        persist.setEnabled(changed)

    def browse_path():
        nonlocal changed
        node = selected()
        if node is None:
            return
        path = QFileDialog.getExistingDirectory(dialog, t('dir.browse'), node['cwd'])
        if path:
            node['cwd'] = path
            changed = True
            refresh()

    browse.clicked.connect(browse_path)
    tree.currentItemChanged.connect(lambda: browse.setEnabled(selected() is not None))
    tree.setCurrentItem(paths[0][0])
    refresh()
    try:
        if dialog.exec():
            if changed and persist.isChecked() and not store(window, name, data):
                return
            launch(window, name, data, new_window=fresh.isChecked())
    finally:
        dialog.deleteLater()
