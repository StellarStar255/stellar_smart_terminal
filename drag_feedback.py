"""Drop actions shared by tab and pane drags."""
from PyQt6.QtCore import QPoint, QRect, Qt
from i18n import t


def color(kind, theme):
    light = theme.get('is_light_theme')
    dark, bright = {
        'split': ('#7138c9', '#bc92ff'),
        'merge': ('#067452', '#53dfae'),
        'detach': ('#125db4', '#72b6ff'),
        'stay': ('#505967', '#b8c1d0'),
    }[kind]
    return (dark, '#ffffff') if light else (bright, '#101421')


def split_label(zone):
    orientation, before = zone[-2:]
    if orientation == Qt.Orientation.Horizontal:
        return '←  ' + t('tab.drag_left') if before else '→  ' + t('tab.drag_right')
    return '↑  ' + t('tab.drag_above') if before else '↓  ' + t('tab.drag_below')


def share(modifiers):
    if modifiers & Qt.KeyboardModifier.ShiftModifier:
        return 1 / 3
    if modifiers & Qt.KeyboardModifier.ControlModifier:
        return 2 / 3
    return .5


def fraction(ratio):
    return '½' if ratio == .5 else ('⅓' if ratio < .5 else '⅔')


def sizes(available, before, ratio, previous=None):
    """Keep relative sizes of the original panes on the remaining side."""
    incoming = max(1, round(available * ratio))
    weights = previous or [1]
    if not sum(weights):
        weights = [1] * len(weights)
    rest = [round((available - incoming) * w / sum(weights)) for w in weights]
    rest[-1] += available - incoming - sum(rest)
    return [incoming, *rest] if before else [*rest, incoming]


def swapping(terminal, zone):
    from PyQt6.QtWidgets import QSplitter
    target, orientation, before = zone
    parent = terminal.parent()
    return (isinstance(parent, QSplitter) and target.parent() is parent
            and parent.orientation() == orientation
            and parent.indexOf(terminal) == parent.indexOf(target) + (-1 if before else 1))


class NavigatorDrop:
    """Preview a destination without activating it or stealing the mouse grab."""

    def __init__(self, preview):
        self.preview = preview
        self.original = preview._thumb, preview._details
        self.panel = self.target = self.handle = None
        self.bounds = self.badge = None
        self.since = 0.
        self.reveal_point = None
        self.scroll = EdgeScroll()

    def clear(self):
        from PyQt6 import sip
        if self.badge is not None and not sip.isdeleted(self.badge):
            self.badge.hide()
            self.badge.deleteLater()
        self.badge = None
        if self.panel is not None and not sip.isdeleted(self.panel):
            self.panel._set_hovered_item(None)
        if self.target is not None:
            self.preview._thumb, self.preview._details = self.original
            self.preview.update()
        self.panel = self.target = None

    def _show_detach(self, panel, item, footer):
        from PyQt6.QtWidgets import QLabel
        listing = panel.window_list
        view = listing.viewport()
        if self.panel is not panel or self.target is not None:
            self.clear()
            self.panel = panel
        if self.badge is None:
            self.badge = QLabel(listing)
            self.badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            bg, fg = color('detach', panel._theme)
            self.badge.setStyleSheet(f'background: {bg}; color: {fg}; border-radius: 5px; font-weight: bold;')
        if footer:
            rect = listing.drag_hint_label.geometry()
        elif item is not None:
            rect = listing.visualItemRect(item).intersected(view.rect()).translated(view.pos())
        else:
            # Do not insert a row or change the scroll range during a drag.
            last = next((listing.item(i) for i in reversed(range(listing.count()))
                         if not listing.isRowHidden(i)), None)
            y = max(0, listing.visualItemRect(last).bottom() + 1) if last else 0
            rect = QRect(QPoint(0, y), view.rect().bottomRight()).translated(view.pos())
        metrics = self.badge.fontMetrics()
        rect.setHeight(min(rect.height(), metrics.height() + 14))
        label = '+  ' + t('tab.drag_detach')
        self.badge.setText(metrics.elidedText(label, Qt.TextElideMode.ElideRight, max(0, rect.width() - 8)))
        self.badge.setGeometry(rect)
        self.badge.show()
        self.badge.raise_()

    def hit(self, source, pos, floating, *, release=False, can_detach=False):
        from PyQt6 import sip
        from PyQt6.QtWidgets import QApplication
        import time

        self.bounds = None
        stay = source, 'stay', None
        if floating is not None and sip.isdeleted(floating):
            floating = None
        edge = getattr(floating, '_edge_tab', None)
        top = QApplication.topLevelAt(pos)
        detach = (source, 'nav_detach', floating) if can_detach else stay
        if edge is not None and not sip.isdeleted(edge):
            # On macOS the visible handle may be a child of the active
            # terminal while AppKit has ordered the floating tool window out.
            for handle in (edge, edge._inline):
                if (handle is None or sip.isdeleted(handle) or not handle.isVisible()
                        or top not in (None, handle.window())
                        or not handle.rect().contains(handle.mapFromGlobal(pos))):
                    continue
                self.clear()
                self.bounds = QRect(handle.mapToGlobal(QPoint()), handle.size())
                self.reveal_point = QPoint(pos)
                if self.handle is not edge:
                    self.handle, self.since = edge, time.monotonic()
                elif not release and time.monotonic() - self.since >= .22:
                    edge.reveal()
                    if floating.isVisible():
                        self.bounds = floating.frameGeometry()
                return detach
            # A row or control can appear underneath the stationary pointer.
            # Keep the promised drop until the user moves to choose a row.
            if (self.handle is edge and self.reveal_point is not None and floating.isVisible()
                    and (pos - self.reveal_point).manhattanLength() <= 6):
                self.bounds = floating.frameGeometry()
                return detach
        self.handle = self.reveal_point = None
        for panel in (floating, getattr(top, 'nav_panel', None)):
            if (panel is None or sip.isdeleted(panel) or not panel.isVisible()
                    or top not in (None, panel.window()) or not panel.rect().contains(panel.mapFromGlobal(pos))):
                continue
            self.bounds = (panel.frameGeometry() if panel.isWindow() else
                           QRect(panel.mapToGlobal(QPoint()), panel.size()))
            listing = panel.window_list
            point = listing.viewport().mapFromGlobal(pos)
            if not release:
                self.scroll.rows(listing, point)
            inside = listing.isVisible() and listing.viewport().rect().contains(point)
            item = listing.itemAt(point) if inside else None
            target = panel._resolve_window(item)
            hint = listing.drag_hint_label
            footer = hint.isVisible() and hint.rect().contains(hint.mapFromGlobal(pos))
            if can_detach and (footer or (inside and (item is None or target is source))):
                if not release:
                    self._show_detach(panel, item, footer)
                return source, 'nav_detach', panel
            if (target is None or target is source or target._closing_in_progress
                    or not (target.isVisible() or target.isMinimized())):
                self.clear()
                return stay
            if not release and (target is not self.target or panel is not self.panel):
                self.clear()
                self.panel, self.target = panel, target
                panel._set_hovered_item(item)
                shot = panel._window_thumbnail(id(target))
                self.preview._thumb = shot if shot is not None and not shot.isNull() else None
                self.preview._details = '→  ' + panel.window_display_name(target)
                self.preview.update()
            return target, 'navigator', panel
        self.scroll.zone = None
        self.clear()
        return None


def prepare_drop(window):
    """Ignore focus transfers caused by reparenting until Qt settles the drop."""
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QSplitter
    pending = getattr(window, '_pending_spring_reflows', None)
    if pending:
        pending.pop('inner', None)
    for splitter in window.tab_widget.findChildren(QSplitter):
        anim = getattr(splitter, '_spring_anim', None)
        if anim is not None:
            sizes = splitter.sizes()
            anim.setCurrentTime(anim.duration())
            splitter.setSizes(sizes)
    guard = getattr(window, '_layout_drop_guard', None)
    if guard is None:
        guard = window._layout_drop_guard = QTimer(window)
        guard.setSingleShot(True)
    guard.start(180)


class EdgeScroll:
    """Dwell before scrolling, then advance one item at a time."""
    def __init__(self):
        self.zone = None
        self.next_step = 0.

    def ready(self, widget, direction):
        import time
        now = time.monotonic()
        if self.zone != (widget, direction):
            self.zone = widget, direction
            self.next_step = now + .25
        if not direction or now < self.next_step:
            return False
        self.next_step = now + .15
        return True

    def tabs(self, bar, pos):
        from PyQt6.QtWidgets import QToolButton
        x = bar.mapFromGlobal(pos).x()
        side = -1 if 0 <= x < 26 else 1 if bar.width() - 40 <= x < bar.width() else 0
        if self.ready(bar, side):
            arrow = Qt.ArrowType.LeftArrow if side < 0 else Qt.ArrowType.RightArrow
            # Some Qt styles draw an icon and expose NoArrow. Only match
            # the tab bar's own scroll controls in that case.
            name = 'ScrollLeftButton' if side < 0 else 'ScrollRightButton'
            for button in bar.findChildren(QToolButton, options=Qt.FindChildOption.FindDirectChildrenOnly):
                matches = button.arrowType() == arrow or (
                    button.arrowType() == Qt.ArrowType.NoArrow and button.objectName() == name)
                if matches and button.isVisible() and button.isEnabled():
                    button.click()
                    return True
        return False

    def window_edge(self, window, pos):
        # A tab bar can end well before the window edge (corner buttons
        # and sidebars). Scroll only the strip, never PTY scrollback.
        from PyQt6.QtCore import QPoint
        bar = window.tab_widget.tabBar()
        local = window.mapFromGlobal(pos)
        rect = window.rect()
        if rect.contains(local):
            if local.x() < 16:
                return self.tabs(bar, bar.mapToGlobal(QPoint(1, 1)))
            if local.x() > rect.right() - 16:
                return self.tabs(bar, bar.mapToGlobal(QPoint(bar.width() - 1, 1)))
        self.zone = None
        return False

    def rows(self, listing, point):
        from PyQt6.QtWidgets import QAbstractItemView
        view = listing.viewport()
        side = 0
        if listing.isVisible() and view.rect().contains(point):
            side = -1 if point.y() < 22 else 1 if point.y() >= view.height() - 22 else 0
        if self.ready(listing, side):
            scroll = listing.verticalScrollBar()
            pixels = listing.verticalScrollMode() == QAbstractItemView.ScrollMode.ScrollPerPixel
            step = max(1, listing.sizeHintForRow(0)) if pixels else 1
            scroll.setValue(scroll.value() + side * step)


def sticky_zone(state, hit, pos):
    """Keep a highlighted side through small movements at its boundary."""
    previous = state.get('sticky_hit')
    if previous and hit and previous[0] is hit[0] and previous != hit:
        if previous[1] in ('split', 'pane') and hit[1] in ('split', 'pane', 'page', 'stay'):
            if (pos - state.get('anchor', pos)).manhattanLength() <= 9:
                if previous[1] == 'pane':
                    if hit[1] == 'pane' and previous[2][0] is hit[2][0]:
                        return previous
                else:
                    page = hit[0]._tab_page_rect()
                    if page and page.contains(pos):
                        return previous
    state['sticky_hit'] = hit
    state['anchor'] = pos
    return hit


def avoid_rect(hit):
    from PyQt6.QtCore import QPoint, QRect
    if not hit:
        return None
    window, kind, zone = hit
    if kind == 'strip':
        return window._tab_drop_strip_rect()
    if kind == 'navigator':
        return QRect(zone.mapToGlobal(QPoint()), zone.size())
    if kind in ('split', 'page', 'pane'):
        hint = window._tab_drop_hint
        center = hint.mapToGlobal(hint.rect().center())
        return QRect(center.x() - 120, center.y() - 24, 240, 48)
    return None


def splitter_sizes(root):
    from PyQt6.QtWidgets import QSplitter
    return [(splitter, splitter.sizes()) for splitter in (root, *root.findChildren(QSplitter))]


def restore_sizes(snapshot):
    from PyQt6 import sip
    for splitter, sizes in snapshot:
        if not sip.isdeleted(splitter) and splitter.count() == len(sizes) and sum(sizes):
            splitter.setSizes(sizes)


def restore_zoom(window):
    from PyQt6 import sip
    zoom = getattr(window, '_pane_zoom', None)
    if not zoom:
        return
    window._pane_zoom = None
    snapshot, hidden, terminal = zoom
    if not sip.isdeleted(terminal):
        terminal._restore_pane_btn.hide()
    for child in reversed(hidden):
        if not sip.isdeleted(child):
            child.show()
    for splitter, _ in snapshot:
        if not sip.isdeleted(splitter):
            splitter._unzoomed_sizes = None
    restore_sizes(snapshot)


def toggle_zoom(window, terminal):
    from PyQt6.QtWidgets import QSplitter
    if getattr(window, '_pane_zoom', None):
        restore_zoom(window)
        return
    idx = window._find_tab_of_terminal_widget(terminal)
    if idx < 0 or len(window.tab_terminals[idx]) < 2:
        terminal.rename_split_requested.emit()
        return
    prepare_drop(window)
    root = window.tab_widget.widget(idx)
    snapshot = splitter_sizes(root)
    for splitter, sizes in snapshot:
        splitter._unzoomed_sizes = sizes
    hidden = []
    window._pane_zoom = snapshot, hidden, terminal
    terminal._restore_pane_btn.show()
    window.active_terminal = terminal
    terminal.setFocus()
    child = terminal
    while child is not root and isinstance(child.parent(), QSplitter):
        parent = child.parent()
        for i in range(parent.count()):
            sibling = parent.widget(i)
            if sibling is not child and not sibling.isHidden():
                hidden.append(sibling)
                sibling.hide()
        child = parent


def destination_label(window, kind, zone, ratio):
    if kind == 'pane':
        term = zone[0]
        name = term.get_split_label()
        if not name:
            terms = window.tab_terminals.get(window.tab_widget.currentIndex(), [])
            name = t('split.pane_default')
            if term in terms:
                name += ' ' + str(terms.index(term) + 1)
    else:
        name = t('pane.whole') + ' · ' + window._editable_tab_title(window.tab_widget.currentIndex())
    if not ratio:
        return '⇄  ' + t('tab.drag_swap') + ' · ' + name
    return f'{split_label(zone)}  {fraction(ratio)} ({ratio:.0%}) · {name}'


def grid_size(term, width, height):
    """Estimate usable cells before the terminal clamps to its minimum grid."""
    cols = int((width-2*term.PADDING)/max(1, term.char_width))
    rows = int((height-2*term.PADDING-term.HEADER_HEIGHT)/max(1, term.char_height))
    return max(0, cols), max(0, rows)


def projected_grids(widget, width, height):
    """Distribute the proposed rectangle through the existing split tree."""
    from PyQt6.QtWidgets import QSplitter
    if not isinstance(widget, QSplitter):
        yield grid_size(widget, width, height)
        return
    weights = widget.sizes()
    total = sum(weights)
    if not total:
        total = len(weights)
        weights = [1] * total
    horizontal = widget.orientation() == Qt.Orientation.Horizontal
    span = (width if horizontal else height) - widget.handleWidth()*(len(weights)-1)
    for i, weight in enumerate(weights):
        part = round(span*weight/total)
        yield from projected_grids(widget.widget(i), part if horizontal else width,
                                   height if horizontal else part)


def capacity(window, kind, zone, ratio, incoming):
    if not ratio or not incoming:
        return ''
    target = zone[0] if kind == 'pane' else window.tab_widget.currentWidget()
    if not target:
        return ''
    width, height = target.width(), target.height()
    horizontal = zone[-2] == Qt.Orientation.Horizontal
    span = (width if horizontal else height) - 2
    new = round(span*ratio)

    def cells(term, length):
        return list(projected_grids(term, length if horizontal else width, height if horizontal else length))

    added = cells(incoming, new)
    if not added:
        return ''
    projected = added + cells(target, span-new)
    columns, rows = zip(*added)

    def extent(values):
        lo, hi = min(values), max(values)
        return str(lo) if lo == hi else f'{lo}–{hi}'

    size = f'≈ {extent(columns)} × {extent(rows)}'
    return space_hint(projected, horizontal) + size


def space_hint(projected, horizontal):
    narrow = any(c < 40 for c, _ in projected)
    short = any(r < 8 for _, r in projected)
    if not narrow and not short:
        return ''
    if (short if horizontal else narrow):
        key = 'pane.try_tab'
    else:
        key = 'pane.try_stack' if horizontal else 'pane.try_side'
    return '⚠ ' + t(key) + ' · '


def splitter_hint(group):
    grids = list(projected_grids(group, group.width(), group.height()))
    return space_hint(grids, group.orientation() == Qt.Orientation.Horizontal)
