"""Machine-local templates. Capture layout only, never infer commands from sessions."""
import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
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


def store(window, name, data):
    def mutate(config):
        saved = config.setdefault(KEY, {})
        if data is None:
            saved.pop(name, None)
        else:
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
    data = dict(tabs=tabs, current=window.tab_widget.currentIndex())
    if not valid(data):
        QMessageBox.warning(window, t('layout.templates'), t('layout.invalid'))
        return
    dialog = QDialog(window)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.setWindowTitle(t('layout.save'))
    dialog.resize(650, 420)
    layout = QVBoxLayout(dialog)
    name = QLineEdit()
    name.setMaxLength(100)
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
            field = QLineEdit()
            fields.append((pane, field))
            form.addRow(label, field)
    scroll.setWidget(content)
    layout.addWidget(scroll)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
    layout.addWidget(buttons)
    buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
    name.textChanged.connect(lambda s: buttons.button(QDialogButtonBox.StandardButton.Save)
                             .setEnabled(bool(s.strip())))
    buttons.rejected.connect(dialog.reject)

    def submit():
        key = name.text().strip()
        if not key or (key in templates() and not confirm(dialog, t('paste.btn_overwrite'), key)):
            return
        for pane, field in fields:
            pane['command'] = field.text().strip()
        if not valid(data):
            QMessageBox.warning(dialog, t('layout.templates'), t('layout.invalid'))
            return
        if store(dialog, key, data):
            dialog.accept()

    buttons.accepted.connect(submit)
    dialog.exec()


def launch(window, name, data):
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
            action = menu.addAction(name.replace('&', '&&'))
            action.triggered.connect(lambda _, n=name, d=data: launch(window, n, d))
        menu.addSeparator()
        delete = menu.addMenu(t('preset.delete'))
        for name in saved:
            delete.addAction(name.replace('&', '&&')).triggered.connect(lambda _, n=name: remove(window, n))
