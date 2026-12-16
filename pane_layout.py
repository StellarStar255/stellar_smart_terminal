"""Pane-only operations on live terminals. No command replay."""
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QSplitter, QSplitterHandle

import drag_feedback
import layout_undo
from i18n import t


class PaneHandle(QSplitterHandle):
    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        remember(self.window())

    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mouseDoubleClickEvent(event)
        splitter = self.splitter()
        i = splitter.indexOf(self)
        if 0 < i < splitter.count():
            w = splitter.window()
            drag_feedback.prepare_drop(w)
            sizes = splitter.sizes()
            total = sizes[i-1] + sizes[i]
            if abs(sizes[i-1] - sizes[i]) > 1:
                change = capture(w)
                sizes[i-1:i+1] = [total // 2, total - total // 2]
                splitter.setSizes(sizes)
                change.offer(w, resized=True)
                w._checkpoint_workspace()
        event.accept()


class PaneSplitter(QSplitter):
    def createHandle(self):
        return PaneHandle(self.orientation(), self)


def capture(w):
    return layout_undo.LayoutUndo(w, w, w.tab_widget.currentWidget(), w.active_terminal)


def center(term):
    return term.mapToGlobal(term.rect().center())


def operate(w, action):
    if action in ('undo', 'redo'):
        layout_undo.replay(w, action == 'redo')
        return
    idx = w.tab_widget.currentIndex()
    terms = w.tab_terminals.get(idx, [])
    if len(terms) < 2:
        w.statusbar.showMessage(t('pane.need_split'), 2500)
        return
    term = w.active_terminal if w.active_terminal in terms else terms[0]
    if action == 'zoom':
        drag_feedback.toggle_zoom(w, term)
        return
    drag_feedback.restore_zoom(w)
    drag_feedback.prepare_drop(w)
    change = capture(w)
    if action == 'swap':
        order = sorted(terms, key=lambda p: (center(p).y(), center(p).x()))
        target = order[(order.index(term) + 1) % len(order)]
        ok = w._exchange_panes(w, term, target)
    else:
        horizontal = action in ('left', 'right')
        before = action in ('left', 'up')
        origin = center(term)
        candidates = []
        for other in terms:
            delta = center(other) - origin
            along, across = (delta.x(), delta.y()) if horizontal else (delta.y(), delta.x())
            if along and (along < 0) == before:
                candidates.append((abs(along) + 2 * abs(across), other))
        if not candidates:
            return
        target = min(candidates, key=lambda pair: pair[0])[1]
        axis = Qt.Orientation.Horizontal if horizontal else Qt.Orientation.Vertical
        ok = w._move_pane_next_to(w, term, target, axis, before)
    if ok:
        w.active_terminal = term
        term.setFocus()
        w._checkpoint_workspace()
        change.offer(w)


KEYS = {'undo': 'Z', 'redo': 'Y', 'zoom': 'Return', 'swap': 'S',
        'left': 'Left', 'right': 'Right', 'up': 'Up', 'down': 'Down'}


def fill(menu, w):
    import app_config
    from PyQt6.QtWidgets import QApplication
    menu.clear()
    for key in KEYS:
        if key in ('zoom', 'left'):
            menu.addSeparator()
        action = w.shortcut_actions['pane_' + key]
        action.setText(t('pane.' + key))
        menu.addAction(action)

    menu.addSeparator()
    idx = w.tab_widget.currentIndex()
    count = len(w.tab_terminals.get(idx, []))
    if not count:
        return
    for key in PRESETS:
        label = t(('layout.' if key in ('horizontal', 'vertical') else 'pane.') + key)
        menu.addAction(label).triggered.connect(
            lambda _, k=key: apply(w, preset(k, len(w.tab_terminals.get(w.tab_widget.currentIndex(), [])))))
    config = app_config.read_config()
    last = getattr(QApplication.instance(), '_pending_pane_layout', None) or config.get(LAST)
    restore = menu.addAction(t('pane.last'))
    restore.setEnabled(bool(slots(last)))
    restore.triggered.connect(lambda: apply(w, last))
    menu.addSeparator()
    menu.addAction(t('pane.save')).triggered.connect(lambda: edit(w))
    saved = config.get(TEMPLATES)
    if isinstance(saved, dict):
        for name, data in saved.items():
            group = menu.addMenu(name.replace('&', '&&'))
            action = group.addAction(t('toolbar_mgr.apply'))
            action.setEnabled(bool(slots(data)))
            action.triggered.connect(lambda _, d=data: apply(w, d))
            group.addAction(t('preset.delete')).triggered.connect(lambda _, n=name: edit(w, n))


PRESETS = ('horizontal', 'vertical', 'grid', 'main_side')
TEMPLATES = 'pane_layout_templates'
LAST = 'last_pane_layout'


def snapshot(root):
    """Only splitter geometry. A leaf is a slot, not a terminal session."""
    if not isinstance(root, QSplitter):
        return None
    return {'vertical': root.orientation() == Qt.Orientation.Vertical,
            'sizes': getattr(root, '_unzoomed_sizes', None) or root.sizes(),
            'children': [snapshot(root.widget(i)) for i in range(root.count())]}


def slots(data):
    def visit(node, depth):
        if depth > 64 or not isinstance(node, dict) or type(node.get('vertical')) is not bool:
            raise ValueError
        sizes, children = node.get('sizes'), node.get('children')
        if (not isinstance(sizes, list) or not isinstance(children, list)
                or not 1 <= len(sizes) == len(children) <= 64
                or any(type(n) is not int or not 0 <= n <= 16777215 for n in sizes)):
            raise ValueError
        return sum(1 if c is None else visit(c, depth + 1) for c in children)
    try:
        count = visit(data, 0)
        return count if count <= 64 else 0
    except ValueError:
        return 0


def preset(key, count):
    def node(vertical, children, sizes=None):
        return dict(vertical=vertical, children=children, sizes=sizes or [1] * len(children))

    if key == 'grid':
        n = max(count, 4)
        return node(True, [node(False, [None] * ((n+1)//2)), node(False, [None] * (n//2))])
    if key == 'main_side':
        return node(False, [None, node(True, [None] * max(2, count-1))], [2, 1])
    return node(key == 'vertical', [None] * max(count, 2))


def remember(w):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance()
    idx = w.tab_widget.currentIndex()
    if len(w.tab_terminals.get(idx, [])) < 2:
        return
    data = snapshot(w.tab_widget.widget(idx))
    if not slots(data):
        return
    if not hasattr(app, '_pane_save_timer'):
        timer = app._pane_save_timer = QTimer(app)
        timer.setSingleShot(True)
        timer.timeout.connect(flush)
        app.aboutToQuit.connect(flush)
    app._pending_pane_layout = data
    app._pane_save_timer.start(500)


def flush():
    import app_config
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance()
    data = getattr(app, '_pending_pane_layout', None)
    if data and app_config.update_config({LAST: data}, description='last pane layout'):
        app._pending_pane_layout = None


def store(w, name, data):
    import app_config

    def update(config):
        saved = config.get(TEMPLATES)
        if not isinstance(saved, dict):
            saved = config[TEMPLATES] = {}
        if data is None:
            saved.pop(name, None)
        else:
            saved[name] = data
        return True

    if not app_config.update_config_with(update, description='pane templates'):
        w.statusbar.showMessage(t('status.config_save_failed'), 4500)
        return False
    return True


def edit(w, remove=None):
    import app_config
    from PyQt6.QtWidgets import QInputDialog
    from workspace_templates import confirm
    if remove is not None:
        if confirm(w, t('preset.delete'), remove):
            store(w, remove, None)
        return
    data = snapshot(w.tab_widget.currentWidget())
    if not slots(data):
        w.statusbar.showMessage(t('layout.invalid'), 3500)
        return
    name, ok = QInputDialog.getText(w, t('pane.save'), t('preset.name_label'))
    name = name.strip()
    if not ok or not name:
        return
    saved = app_config.read_config().get(TEMPLATES)
    if isinstance(saved, dict) and name in saved and not confirm(w, t('pane.replace'), name):
        return
    if store(w, name, data):
        w.statusbar.showMessage(t('pane.saved') + ' · ' + name, 3000)


def apply(w, data):
    count = slots(data)
    idx = w.tab_widget.currentIndex()
    if not count or idx < 0:
        w.statusbar.showMessage(t('layout.invalid'), 3500)
        return
    drag_feedback.restore_zoom(w)
    drag_feedback.prepare_drop(w)
    root = w.tab_widget.widget(idx)
    terms = []

    def collect(widget):
        if isinstance(widget, QSplitter):
            for i in range(widget.count()):
                collect(widget.widget(i))
        else:
            terms.append(widget)

    collect(root)
    if not terms or set(terms) != set(w.tab_terminals[idx]):
        w.statusbar.showMessage(t('pane.failed'), 3500)
        return
    active = w.active_terminal if w.active_terminal in terms else terms[0]
    # Create missing slots as ordinary tabs first. Undo can then put the extra
    # shells on separate tabs without killing work begun after the layout.
    extra = []
    for _ in range(count - len(terms)):
        i = w._add_new_tab(tab_cwd=w.tab_cwds[idx])
        extra.append(w.tab_terminals[i][0])
    w.tab_widget.setCurrentIndex(idx)
    w.active_terminal = active
    change = capture(w)
    for _ in extra:
        taken = w._take_tab_out(w.tab_widget.count() - 1)
        taken['splitter'].deleteLater()
    terms.extend(extra)
    slots_left = iter(terms)
    sizes = []
    obsolete = []
    while root.count():
        widget = root.widget(0)
        widget.setParent(None)
        if isinstance(widget, QSplitter):
            obsolete.append(widget)

    def arrange(parent, node):
        axis = Qt.Orientation.Vertical if node['vertical'] else Qt.Orientation.Horizontal
        parent.setOrientation(axis)
        weights = list(node['sizes'])
        sizes.append((parent, weights))
        for child in node['children']:
            if child is None:
                parent.addWidget(next(slots_left))
            else:
                group = w._styled_splitter(axis)
                parent.addWidget(group)
                arrange(group, child)
                group.show()

    arrange(root, data)
    for remaining in slots_left:
        root.addWidget(remaining)
        weights = sizes[0][1]
        weights.append(max(1, sum(weights) // len(weights)))
    for old in obsolete:
        old.deleteLater()
    w.tab_terminals[idx] = terms
    w._refresh_pane_handles(idx)
    for term in terms:
        term.setUpdatesEnabled(True)
        term.show()
    for group, weights in sizes:
        group.setSizes([max(1, n) * 1000 // max(1, max(weights)) or 1 for n in weights])
    for term in extra:
        w._start_split_process(None, term, w.tab_cwds[idx])
    w.active_terminal = active
    active.setFocus()
    w._checkpoint_workspace()
    change.offer(w, resized=True)
