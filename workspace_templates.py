"""Machine-local templates. Capture layout only, never infer commands from sessions."""
from collections import deque
from copy import deepcopy
import os

from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (QDialog, QProgressBar, QFileDialog, QInputDialog, QPushButton, QHBoxLayout,
                             QTreeWidget, QTreeWidgetItem, QCheckBox, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
                             QScrollArea, QVBoxLayout, QWidget)
from message_box import MessageBox as QMessageBox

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
    box.action(title, danger=True)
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
    tab_layout.check_tabs(window, data['tabs'], lambda: _launch_checked(window, name, data, new_window))


def _launch_checked(window, name, data, new_window):
    tabs = data['tabs']
    commands = [f"{tab['name']}  ›  {pane['cwd']}\n{pane['command']}" for tab in tabs
                for pane in tab_layout.leaves(tab['tree']) if pane.get('command')]
    if commands and not confirm_preset_run(window, dict(name=name, confirm_before_run=True), commands):
        return
    if new_window:
        window = window._open_new_window(empty=True)
        if window is None:
            return
    if getattr(window, '_layout_launcher', None):
        window._layout_launcher.raise_()
        return
    window._layout_launcher = TemplateLauncher(window, name, data)
    window._layout_launcher.begin()


class TemplateLauncher(QDialog):
    """Start at most four shells per tick and retry only failed exec requests."""
    batch_size = 4

    def __init__(self, window, name, data):
        super().__init__(window)
        self.owner = window
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setWindowTitle(t('layout.templates'))
        self.setMinimumWidth(400)
        self.tabs = deque(enumerate(data['tabs']))
        self.current = data['current']
        self.selected = None
        self.pending = deque()
        self.starting = []
        self.failed = []
        self.reveal = QTimer(self)
        self.reveal.setSingleShot(True)
        self.reveal.timeout.connect(self.show)
        self.timer = QTimer(self)
        self.timer.setInterval(60)
        self.timer.timeout.connect(self.advance)
        self.finished.connect(self.finish_launch)
        layout = QVBoxLayout(self)
        self.label = QLabel()
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setText(name)
        layout.addWidget(self.label)
        self.progress = QProgressBar()
        self.progress.setRange(0, sum(1 for tab in data['tabs'] for _ in tab_layout.leaves(tab['tree'])))
        self.progress.setFormat('%v / %m')
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        row = QHBoxLayout()
        self.retry = QPushButton(t('transfer.retry_failed'))
        self.retry.clicked.connect(self.retry_failed)
        self.retry.hide()
        row.addWidget(self.retry)
        self.cancel = QPushButton(t('transfer.cancel'))
        self.cancel.clicked.connect(self.reject)
        row.addWidget(self.cancel)
        layout.addLayout(row)

    def begin(self):
        if self.progress.maximum() > self.batch_size:
            self.show()
        else:
            self.reveal.start(500)
        self.timer.start()
        self.advance()

    def finish_launch(self):
        self.timer.stop()
        self.reveal.stop()
        self.owner._layout_launcher = None
        # A split layout is built as one tree. Remove only the empty panes
        # we created but never submitted, leaving running/retryable panes intact.
        if not self.owner._closing_in_progress:
            for term, node in self.pending:
                if node is None or sip.isdeleted(term) or term._cleaned_up or term.has_started():
                    continue
                index = self.owner._find_tab_of_terminal(term)
                if index is None or len(self.owner.tab_terminals[index]) <= 1:
                    continue
                self.owner._detach_pane(term)
                if self.owner.active_terminal is term:
                    self.owner.active_terminal = self.owner.tab_terminals[index][0]
                    self.owner.active_terminal.setFocus()
                term.cleanup()
                term.deleteLater()
        self.pending.clear()
        self.tabs.clear()

    def retry_failed(self):
        for term, request in self.failed:
            if not sip.isdeleted(term) and not term._cleaned_up and term._failed_process_start is request:
                self.pending.append((term, None))
        self.failed.clear()
        self.progress.setValue(self.progress.maximum() - len(self.pending))
        self.retry.hide()
        self.cancel.setText(t('transfer.cancel'))
        self.label.setText(t('transfer.retry_failed'))
        self.timer.start()

    def advance(self):
        if self.owner._closing_in_progress:
            self.reject()
            return
        remaining = []
        for term in self.starting:
            if not sip.isdeleted(term) and not term._cleaned_up:
                if term.is_starting():
                    remaining.append(term)
                    continue
                if term._failed_process_start:
                    self.failed.append((term, term._failed_process_start))
            self.progress.setValue(self.progress.value() + 1)
        self.starting = remaining
        for _ in range(self.batch_size - len(remaining)):
            if not self.pending:
                if not self.tabs:
                    break
                index, tab = self.tabs.popleft()
                tab_layout.open_tab(self.owner, tab, pending=self.pending)
                if index == self.current:
                    self.selected = self.owner.active_terminal
                    self.selected_dir = self.selected._working_dir
            term, node = self.pending.popleft()
            if sip.isdeleted(term) or term._cleaned_up or term.has_started():
                self.progress.setValue(self.progress.value() + 1)
                continue
            if node is None:
                if not term._failed_process_start:
                    self.progress.setValue(self.progress.value() + 1)
                    continue
                term.start_process(*term._failed_process_start)
            else:
                term.start_process([tab_layout.get_terminal_shell()], cwd=node['cwd'],
                                   preset_commands=(node['command'],) if node.get('command') else ())
            self.starting.append(term)
        if self.starting or self.pending or self.tabs:
            return
        self.timer.stop()
        if self.selected and not sip.isdeleted(self.selected):
            idx = self.owner._find_tab_of_terminal(self.selected)
            if idx is not None:
                self.owner._validated_tab_dir = self.selected_dir
                try:
                    self.owner.tab_widget.setCurrentIndex(idx)
                finally:
                    self.owner._validated_tab_dir = None
                self.owner.active_terminal = self.selected
                self.selected.setFocus()
        if self.failed:
            self.label.setText(f"{t('status.start_failed')} · {len(self.failed)}")
            self.cancel.setText(t('common.close'))
            self.retry.show()
            self.show()
        else:
            self.accept()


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


def selected_layout(data, selected):
    """Filter a launch copy, preserving the saved split sizes and active tab."""
    def prune(node):
        if 'children' not in node:
            return node if id(node) in selected else None
        children, sizes = [], []
        for child, size in zip(node['children'], node['sizes']):
            kept = prune(child)
            if kept is not None:
                children.append(kept)
                sizes.append(size)
        if children:
            return dict(node, children=children, sizes=sizes)

    tabs = []
    current = 0
    for index, tab in enumerate(data['tabs']):
        tree = prune(tab['tree'])
        if tree:
            if index == data['current']:
                current = len(tabs)
            tabs.append(dict(tab, tree=tree))
    return dict(tabs=tabs, current=current)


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
            item.setCheckState(0, Qt.CheckState.Checked)
            paths.append((item, node))

    for tab in data['tabs']:
        append(QTreeWidgetItem(tree, [tab['name']]), tab['tree'], 1)
    for item, _ in paths:
        parent = item.parent()
        while parent:
            parent.setFlags(parent.flags() | Qt.ItemFlag.ItemIsAutoTristate)
            parent.setCheckState(0, Qt.CheckState.Checked)
            parent = parent.parent()
    tree.expandAll()
    skip = QPushButton(t('layout.skip_missing'))
    skip.hide()
    layout.addWidget(skip)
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

    check = None
    retry = QPushButton(t('window.refresh'))
    controls.insertWidget(1, retry)

    missing = []
    checking = True

    def update_open():
        selected_items = [item for item, _ in paths if item.checkState(0) == Qt.CheckState.Checked]
        blocked = any(item in missing for item in selected_items)
        skip.setVisible(not checking and blocked and len(missing) < len(paths))
        buttons.button(QDialogButtonBox.StandardButton.Open).setEnabled(
            not checking and bool(selected_items) and not blocked)

    def skip_missing():
        for item in missing:
            item.setCheckState(0, Qt.CheckState.Unchecked)

    skip.clicked.connect(skip_missing)
    tree.itemChanged.connect(update_open)

    def refresh():
        nonlocal check, checking
        checking = True
        skip.hide()
        if check is not None:
            check.stop()
            check.deleteLater()
        retry.setEnabled(False)
        buttons.button(QDialogButtonBox.StandardButton.Open).setEnabled(False)
        for item, node in paths:
            item.setText(1, '…  ' + node['cwd'])
        check = tab_layout.check_paths(dialog, (node['cwd'] for _, node in paths), checked)

    def checked(results):
        nonlocal check, checking
        check = None
        retry.setEnabled(True)
        missing.clear()
        for item, node in paths:
            valid_path = results.get(node['cwd'])
            if not valid_path:
                missing.append(item)
            item.setText(1, ('' if valid_path else '⚠  ') + node['cwd'])
            item.setToolTip(1, node['cwd'] if valid_path is not None else t('layout.timeout'))
        checking = False
        update_open()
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
            persist.setEnabled(True)
            refresh()

    retry.clicked.connect(refresh)
    browse.clicked.connect(browse_path)
    tree.currentItemChanged.connect(lambda: browse.setEnabled(selected() is not None))
    tree.setCurrentItem(paths[0][0])
    refresh()
    try:
        if dialog.exec() and check is None and buttons.button(QDialogButtonBox.StandardButton.Open).isEnabled():
            if changed and persist.isChecked() and not store(window, name, data):
                return
            selected_ids = {id(node) for item, node in paths if item.checkState(0) == Qt.CheckState.Checked}
            _launch_checked(window, name, selected_layout(data, selected_ids), fresh.isChecked())
    finally:
        dialog.deleteLater()
