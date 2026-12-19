"""Pane-only operations on live terminals. No command replay."""
import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QSplitter, QSplitterHandle, QToolTip

import drag_feedback
import layout_undo
from i18n import t


def page_root(splitter):
    while isinstance(splitter.parentWidget(), PaneSplitter):
        splitter = splitter.parentWidget()
    return splitter


def locked(splitter):
    return getattr(page_root(splitter), '_pane_sizes_locked', False)


def fixed_indices(group):
    return tuple(i for i in range(1, group.count()) if getattr(group.handle(i), 'fixed', False))


def protected(group, *, subtree=False):
    if not isinstance(group, PaneSplitter):
        return False
    return bool(locked(group) or fixed_indices(group) or
                (subtree and any(fixed_indices(g) for g in group.findChildren(PaneSplitter))))


def blocked(w, *groups, subtree=False):
    if any(protected(group, subtree=subtree) for group in groups):
        w.statusbar.showMessage(t('pane.unlock_first'), 3500)
        return True
    return False


def set_fixed(group, indices):
    for i in range(1, group.count()):
        group.handle(i).fixed = i in indices


def refresh_locks(root):
    if not isinstance(root, PaneSplitter):
        return
    def visit(group, inherited):
        fixed = fixed_indices(group)
        for i in range(group.count()):
            widget = group.widget(i)
            marked = inherited or i in fixed or i+1 in fixed
            if isinstance(widget, PaneSplitter):
                visit(widget, marked)
            elif hasattr(widget, '_header_grip'):
                widget._header_grip.setText('🔒' if marked else '⋮⋮')
            if i:
                group.handle(i).update_cursor()
    visit(root, locked(root))


def add_lock(menu, splitter, divider=None):
    root = page_root(splitter)
    action = menu.addAction(t('pane.lock'))
    action.setCheckable(True)
    action.setChecked(locked(root))

    def toggle(on, handle=None):
        w = root.window()
        drag_feedback.prepare_drop(w)
        change = capture(w)
        if handle is None:
            root._pane_sizes_locked = on
        else:
            handle.fixed = on
        refresh_locks(root)
        change.offer(w, resized=True, operation='lock')
        w._checkpoint_workspace()

    action.triggered.connect(toggle)
    if divider is not None:
        single = menu.addAction(t('pane.fixed'))
        single.setCheckable(True)
        single.setChecked(divider.fixed)
        single.setEnabled(not locked(root))
        single.triggered.connect(lambda checked: toggle(checked, divider))


def balance(splitter, recursive=False, *, by_count=False):
    """Equalize adjacent children, respecting frozen divider positions."""
    w = splitter.window()
    if locked(splitter):
        w.statusbar.showMessage(t('pane.unlock_first'), 3000)
        return
    drag_feedback.restore_zoom(w)
    drag_feedback.prepare_drop(w)
    change = capture(w)

    # Weight each subtree by its leaf count. A nested same-axis divider
    # consumes space of its own, so reserve it before allocating pixels.
    counts = {}
    def count(child):
        if not isinstance(child, PaneSplitter):
            return 1
        if child not in counts:
            counts[child] = sum(count(child.widget(i)) for i in range(child.count()))
        return counts[child]

    def distribute(group):
        sizes = group.sizes()
        start = 0
        for end in (*fixed_indices(group), len(sizes)):
            children = [group.widget(i) for i in range(start, end)]
            weights = [count(child) if by_count else 1 for child in children]
            gaps = [child.handleWidth() * (child.count()-1)
                    if by_count and isinstance(child, PaneSplitter) and child.orientation() == group.orientation()
                    else 0 for child in children]
            total = max(0, sum(sizes[start:end])-sum(gaps))
            divisor = max(1, sum(weights))
            units = previous = 0
            for index, (weight, gap) in enumerate(zip(weights, gaps), start):
                units += weight
                boundary = round(total*units/divisor)
                sizes[index] = boundary-previous+gap
                previous = boundary
            start = end
        group.setSizes(sizes)
        if recursive or by_count:
            for i in range(group.count()):
                if isinstance(group.widget(i), PaneSplitter):
                    distribute(group.widget(i))
    distribute(splitter)
    change.offer(w, resized=True, operation='balance')
    w._checkpoint_workspace()


def balance_actions(menu, splitter):
    menu.addAction(t('pane.by_count')).triggered.connect(lambda: balance(page_root(splitter), by_count=True))
    for key, target, recursive in [('balance', page_root(splitter), True), ('level', splitter, False)]:
        action = menu.addAction(t('pane.'+key))
        action.triggered.connect(lambda _, group=target, deep=recursive: balance(group, deep))


def snapped(value, total):
    for fraction in (.25, 1/3, .5, 2/3, .75):
        target = round(total*fraction)
        if abs(value-target) <= min(6, total*.02):
            return target
    return value


class PaneHandle(QSplitterHandle):
    change = None
    fixed = False

    def update_cursor(self):
        if self.fixed or locked(self.splitter()):
            self.setCursor(Qt.CursorShape.ForbiddenCursor)
            self.setToolTip(t('pane.fixed' if self.fixed else 'pane.lock'))
        else:
            self.setCursor(Qt.CursorShape.SplitHCursor if self.orientation() == Qt.Orientation.Horizontal
                           else Qt.CursorShape.SplitVCursor)
            self.setToolTip('')

    def hover_grip(self, expand):
        # Enlarge only the mouse target, never the space between the PTYs.
        group = self.splitter()
        i = group.indexOf(self)
        if i <= 0 or i >= group.count() or not self.isVisible():
            return
        horizontal = group.orientation() == Qt.Orientation.Horizontal
        size = self.width() if horizontal else self.height()
        if expand and size < 10:
            self._normal_span = size
        normal = getattr(self, '_normal_span', size)
        span = 10 if expand else normal
        if size == span:
            return
        edge = group.widget(i).pos()
        start = (edge.x() if horizontal else edge.y()) - (span+group.handleWidth())//2
        if horizontal:
            self.setGeometry(start, 0, span, group.height())
        else:
            self.setGeometry(0, start, group.width(), span)
        self.raise_()

    def leaveEvent(self, event):
        self.hover_grip(False)
        super().leaveEvent(event)

    def enterEvent(self, event):
        self.hover_grip(True)
        self.update_cursor()
        super().enterEvent(event)

    def contextMenuEvent(self, event):
        from PyQt6.QtWidgets import QMenu
        menu = QMenu(self)
        balance_actions(menu, self.splitter())
        add_lock(menu, self.splitter(), self)
        menu.exec(event.globalPos())
        menu.deleteLater()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        splitter = self.splitter()
        if self.fixed or locked(splitter):
            event.accept()
            return
        w = self.window()
        drag_feedback.prepare_drop(w)
        self.change = capture(w)
        self.origin = event.globalPosition().toPoint()
        self.original = splitter.sizes()
        event.accept()

    def mouseMoveEvent(self, event):
        if not self.change or not event.buttons() & Qt.MouseButton.LeftButton:
            return
        splitter = self.splitter()
        i = splitter.indexOf(self)
        if self.fixed or locked(splitter) or not 0 < i < len(self.original) == splitter.count():
            return
        horizontal = splitter.orientation() == Qt.Orientation.Horizontal
        point = event.globalPosition().toPoint()
        delta = point - self.origin
        value = self.original[i-1] + (delta.x() if horizontal else delta.y())
        total = sum(self.original[i-1:i+1])
        if not event.modifiers() & Qt.KeyboardModifier.AltModifier:
            value = snapped(value, total)
        start = splitter.widget(i-1).pos()
        value = max(1, min(total-1, value))
        if fixed_indices(splitter):
            sizes = list(self.original)
            sizes[i-1:i+1] = [value, total-value]
            splitter.setSizes(sizes)
        else:
            self.moveSplitter((start.x() if horizontal else start.y()) + value)
        left, right = splitter.sizes()[i-1:i+1]
        percent = round(100*left/max(1, left+right))
        hint = drag_feedback.splitter_hint(splitter)
        QToolTip.showText(point, hint + f'{percent}% / {100-percent}%', self)
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)
        QToolTip.hideText()
        change, self.change = self.change, None
        if change and self.original != self.splitter().sizes():
            w = self.window()
            change.offer(w, resized=True, operation='resize')
            w._checkpoint_workspace()
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mouseDoubleClickEvent(event)
        splitter = self.splitter()
        i = splitter.indexOf(self)
        if not self.fixed and not locked(splitter) and 0 < i < splitter.count():
            w = splitter.window()
            drag_feedback.prepare_drop(w)
            sizes = splitter.sizes()
            total = sizes[i-1] + sizes[i]
            if abs(sizes[i-1] - sizes[i]) > 1:
                change = capture(w)
                sizes[i-1:i+1] = [total // 2, total - total // 2]
                splitter.setSizes(sizes)
                change.offer(w, resized=True, operation='resize')
                w._checkpoint_workspace()
        event.accept()


class PaneSplitter(QSplitter):
    def createHandle(self):
        return PaneHandle(self.orientation(), self)


def capture(w):
    return layout_undo.LayoutUndo(w, w, w.tab_widget.currentWidget(), w.active_terminal)


def center(term):
    return term.mapToGlobal(term.rect().center())


def focus_neighbor(w, direction):
    """Prefer an overlapping edge, then the closest aligned center."""
    terms = w.tab_terminals.get(w.tab_widget.currentIndex(), [])
    current = w.active_terminal
    if current not in terms or len(terms) < 2:
        return
    horizontal = direction in ('left', 'right')
    sign = -1 if direction in ('left', 'up') else 1

    def axes(term):
        point = center(term)
        if horizontal:
            return point.x(), point.y(), term.width(), term.height()
        return point.y(), point.x(), term.height(), term.width()

    x, y, width, height = axes(current)
    candidates = []
    for term in terms:
        if term is current or not term.isVisible():
            continue
        a, b, length, span = axes(term)
        gap = sign*(a-x)-(width+length)/2
        if gap < -1:
            continue
        offset = abs(b-y)
        candidates.append(((offset >= (span+height)/2, gap, offset), term))
    if candidates:
        target = min(candidates, key=lambda pair: pair[0])[1]
        w.active_terminal = target
        target.setFocus(Qt.FocusReason.ShortcutFocusReason)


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
        change.offer(w, operation='swap' if action == 'swap' else 'move')


KEYS = {'undo': 'Z', 'redo': 'Y', 'zoom': 'Return', 'swap': 'S',
        'left': 'Left', 'right': 'Right', 'up': 'Up', 'down': 'Down'}


def fill(menu, w):
    import app_config
    from PyQt6.QtWidgets import QApplication
    import pane_gallery
    from PyQt6.QtGui import QIcon
    menu.clear()
    gallery = menu.addAction(t('pane.gallery'))
    gallery.setEnabled(bool(w.tab_terminals.get(w.tab_widget.currentIndex())))
    gallery.triggered.connect(lambda: pane_gallery.show(w))
    menu.addSeparator()
    current = w.tab_widget.currentWidget()
    if isinstance(current, PaneSplitter) and current.count() > 1:
        term = w.active_terminal
        group = term.parentWidget() if term and current.isAncestorOf(term) else current
        balance_actions(menu, group)
        add_lock(menu, current)
    for direction in ('left', 'right', 'up', 'down'):
        action = w.shortcut_actions['pane_focus_'+direction]
        action.setText(t('pane.focus_'+direction))
        menu.addAction(action)
    menu.addSeparator()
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
        action = w.shortcut_actions['pane_' + key]
        action.setText(label(key))
        action.setIcon(QIcon(pane_gallery.diagram(w, preset(key, count))))
        menu.addAction(action)
    config = app_config.read_config()
    last = getattr(QApplication.instance(), '_pending_pane_layout', None) or config.get(LAST)
    restore = menu.addAction(t('pane.last'))
    restore.setEnabled(bool(slots(last)))
    restore.triggered.connect(lambda: apply(w, last))
    menu.addSeparator()
    menu.addAction(t('pane.save')).triggered.connect(lambda: edit(w))
    saved = config.get(TEMPLATES)
    if isinstance(saved, dict):
        for name in favorites(config):
            if name in saved and slots(saved[name]):
                star = menu.addAction('★ ' + name.replace('&', '&&'))
                star.triggered.connect(lambda _, d=saved[name]: apply(w, d))
        for name, data in saved.items():
            group = menu.addMenu(name.replace('&', '&&'))
            if slots(data):
                group.setIcon(QIcon(pane_gallery.diagram(w, data)))
            action = group.addAction(t('toolbar_mgr.apply'))
            action.setEnabled(bool(slots(data)))
            action.triggered.connect(lambda _, d=data: apply(w, d))
            group.addAction(t('preset.delete')).triggered.connect(lambda _, n=name: edit(w, n))


PRESETS = ('horizontal', 'vertical', 'grid', 'main_side')
TEMPLATES = 'pane_layout_templates'
PINS = 'pane_layout_favorites'
BINDINGS = 'pane_layout_bindings'


def favorites(config):
    pins = config.get(PINS)
    return [v for v in pins if isinstance(v, str)] if isinstance(pins, list) else []


def bindings(config):
    saved = config.get(BINDINGS)
    if not isinstance(saved, dict):
        return {}
    return {k: v for k, v in saved.items() if k in ('1', '2', '3') and isinstance(v, str)}


def retarget(config, old, new=''):
    config[PINS] = [new if name == old else name for name in favorites(config) if name != old or new]
    config[BINDINGS] = {k: new if v == old else v for k, v in bindings(config).items()}


LAST = 'last_pane_layout'


def workspace_panes(root):
    """Follow visual tree order even after moving a pane between splitters."""
    if isinstance(root, QSplitter):
        for i in range(root.count()):
            yield from workspace_panes(root.widget(i))
    else:
        yield root


def workspace_preferences(term, default_forward):
    prefs = {}
    if not term.output_marker_enabled:
        prefs['output_marker_enabled'] = False
    if term.independent_font_size:
        prefs['terminal_font_size_override'] = term.term_font.pointSize()
    if term._mouse_click_forward_enabled != default_forward:
        prefs['mouse_click_forward_enabled'] = term._mouse_click_forward_enabled
    return prefs


def restore_preferences(term, prefs):
    term.set_output_marker_enabled(prefs.get('output_marker_enabled') is not False)
    point_size = prefs.get('terminal_font_size_override')
    if type(point_size) is int and 8 <= point_size <= 32:
        term.independent_font_size = True
        term.apply_font_size(point_size)
    forward = prefs.get('mouse_click_forward_enabled')
    if isinstance(forward, bool):
        term.set_mouse_click_forward_enabled(forward)


def workspace_details(root, default_forward):
    return [dict(cwd=term.get_cwd() or term._working_dir or '', label=term.get_split_label() or '',
                 preferences=workspace_preferences(term, default_forward))
            for term in workspace_panes(root)]


def pending_directory(term):
    """A restored pane keeps its own directory until launch or an explicit directory change."""
    cwd = getattr(term, '_restored_pane_cwd', None)
    if cwd and cwd == term._working_dir and not term.has_started() and os.path.isdir(cwd):
        return cwd
    return None


def restore_details(root, details):
    if not isinstance(details, list):
        return
    for term, item in zip(workspace_panes(root), details):
        if not isinstance(item, dict) or term.has_started():
            continue
        # Older snapshots only stored preferences on the tab. Leave those
        # first-slot settings intact when a detail contains just cwd and label.
        prefs = item.get('preferences')
        if isinstance(prefs, dict):
            restore_preferences(term, prefs)
        cwd, label = item.get('cwd'), item.get('label')
        if isinstance(cwd, str) and os.path.isabs(cwd) and os.path.isdir(cwd):
            term.set_working_dir(cwd)
            term._restored_pane_cwd = cwd
        if isinstance(label, str) and label.strip():
            term.set_split_label(label)


def snapshot(root, *, workspace=False):
    """Only splitter geometry. A leaf is a slot, not a terminal session."""
    if not isinstance(root, QSplitter):
        return None
    data = {'vertical': root.orientation() == Qt.Orientation.Vertical,
            'sizes': getattr(root, '_unzoomed_sizes', None) or root.sizes(),
            'children': [snapshot(root.widget(i), workspace=workspace) for i in range(root.count())]}
    if workspace:
        data.update(locked=locked(root), fixed=list(fixed_indices(root)))
    return data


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


def equivalent(current, desired):
    """Compare proportions, allowing a pixel of rounding per divider."""
    if current is None or desired is None:
        return current is desired
    sizes, weights = current['sizes'], desired['sizes']
    if current['vertical'] != desired['vertical'] or len(sizes) != len(weights):
        return False
    total = sum(weights)
    if total and any(abs(a - b * sum(sizes) / total) > 1 for a, b in zip(sizes, weights)):
        return False
    return all(equivalent(a, b) for a, b in zip(current['children'], desired['children']))


def label(key):
    return t(('layout.' if key in ('horizontal', 'vertical') else 'pane.') + key)


def expanded(data, count):
    extra = count - slots(data)
    if extra <= 0:
        return data
    sizes = data['sizes']
    return dict(vertical=data['vertical'], children=data['children'] + [None]*extra,
                sizes=sizes + [max(1, sum(sizes)//len(sizes))]*extra)


def select(w, key):
    count = len(w.tab_terminals.get(w.tab_widget.currentIndex(), []))
    if not count:
        return
    if isinstance(key, int):
        import app_config
        config = app_config.read_config()
        saved = config.get(TEMPLATES)
        if not isinstance(saved, dict):
            saved = {}
        bound = bindings(config).get(str(key+1))
        if bound is not None:
            if bound and bound in saved:
                apply(w, saved[bound])
            else:
                w.statusbar.showMessage(t('pane.unbound'), 3000)
            return
        if key >= len(saved):
            w.statusbar.showMessage(t('layout.invalid'), 3000)
            return
        apply(w, list(saved.values())[key])
    else:
        apply(w, preset(key, count))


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
            retarget(config, name)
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


def apply(w, data, *, restoring=False):
    count = slots(data)
    idx = w.tab_widget.currentIndex()
    if not count or idx < 0:
        w.statusbar.showMessage(t('layout.invalid'), 3500)
        return
    root = w.tab_widget.widget(idx)
    data = expanded(data, len(w.tab_terminals[idx]))
    if equivalent(snapshot(root), data):
        return
    if not restoring and blocked(w, root, subtree=True):
        return
    drag_feedback.restore_zoom(w)
    drag_feedback.prepare_drop(w)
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
        if restoring:
            term = w._create_terminal()
            term.set_working_dir(w.tab_cwds[idx])
            terms.append(term)
            continue
        i = w._add_new_tab(tab_cwd=w.tab_cwds[idx])
        extra.append(w.tab_terminals[i][0])
    w.tab_widget.setCurrentIndex(idx)
    w.active_terminal = active
    change = None if restoring else capture(w)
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
        if restoring and isinstance(node.get('fixed'), list):
            set_fixed(parent, [i for i in node['fixed'] if type(i) is int])

    if restoring:
        root._pane_sizes_locked = data.get('locked') is True
    arrange(root, data)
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
    if restoring:
        return
    active.setFocus()
    w._checkpoint_workspace()
    change.offer(w, resized=True, operation='layouts')
