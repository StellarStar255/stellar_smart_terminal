"""Data-only snapshots for reopening tabs and explicitly saved workspaces."""
import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QSplitter

from dialogs import get_terminal_shell
from i18n import t


def capture_tab(window, index):
    page = window._synced_tab_splitter(index)
    cwd = window.tab_cwds.get(index) or window._window_cwd

    def capture(widget):
        if isinstance(widget, QSplitter):
            return dict(vertical=widget.orientation() == Qt.Orientation.Vertical,
                        sizes=widget.sizes(),
                        children=[capture(widget.widget(i)) for i in range(widget.count())])
        request = widget._process_start_token
        fallback = request[1] if request and widget._ssh_recovery is None else widget._working_dir
        return dict(cwd=widget.get_cwd() or fallback or cwd,
                    label=widget.get_split_label() or '',
                    active=widget is window.active_terminal)

    return dict(name=window._editable_tab_title(index), tree=capture(page))


def leaves(node):
    if 'children' in node:
        for child in node['children']:
            yield from leaves(child)
    else:
        yield node


def available(window, tabs):
    for tab in tabs:
        for pane in leaves(tab['tree']):
            if not os.path.isdir(pane['cwd']):
                window.statusbar.showMessage(f"{t('layout.missing')} — {pane['cwd']}", 8000)
                return False
    return True


def open_tab(window, tab):
    panes = []
    splitters = []

    def build(node):
        if 'children' not in node:
            term = window._create_terminal()
            term.set_working_dir(node['cwd'])
            term.set_split_label(node['label'])
            panes.append((term, node))
            return term
        splitter = window._styled_splitter(
            Qt.Orientation.Vertical if node['vertical'] else Qt.Orientation.Horizontal)
        splitters.append((splitter, node['sizes']))
        for child in node['children']:
            splitter.addWidget(build(child))
        return splitter

    page = build(tab['tree'])
    page._custom_tab_name = tab['name']
    selected, info = next((pair for pair in panes if pair[1]['active']), panes[0])
    index = window._add_new_tab(external_splitter=page,
                                external_terminals=[term for term, _ in panes],
                                tab_name=tab['name'], tab_cwd=info['cwd'])
    for splitter, sizes in splitters:
        if any(sizes):
            splitter.setSizes(sizes)
    window.active_terminal = selected
    selected.setFocus()
    for term, node in panes:
        term.start_process([get_terminal_shell()], cwd=node['cwd'],
                           preset_commands=(node['command'],) if node.get('command') else ())
    return index
