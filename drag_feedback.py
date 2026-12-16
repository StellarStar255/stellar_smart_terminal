"""Drop actions shared by tab and pane drags."""
from PyQt6.QtCore import Qt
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
        self.since = 0.

    def clear(self):
        from PyQt6 import sip
        if self.panel is not None and not sip.isdeleted(self.panel):
            self.panel._set_hovered_item(None)
        if self.target is not None:
            self.preview._thumb, self.preview._details = self.original
            self.preview.update()
        self.panel = self.target = None

    def hit(self, source, pos, floating, *, release=False):
        from PyQt6 import sip
        from PyQt6.QtWidgets import QApplication
        import time

        stay = source, 'stay', None
        if floating is not None and sip.isdeleted(floating):
            floating = None
        edge = getattr(floating, '_edge_tab', None)
        top = QApplication.topLevelAt(pos)
        if (edge is not None and not sip.isdeleted(edge) and edge.isVisible()
                and edge.frameGeometry().contains(pos) and top in (None, edge)):
            self.clear()
            if self.handle is not edge:
                self.handle, self.since = edge, time.monotonic()
            elif not release and time.monotonic() - self.since >= .22:
                edge.reveal()
                self.handle = None
            return stay
        self.handle = None
        for panel in (floating, getattr(top, 'nav_panel', None)):
            if (panel is None or sip.isdeleted(panel) or not panel.isVisible()
                    or top not in (None, panel.window()) or not panel.rect().contains(panel.mapFromGlobal(pos))):
                continue
            listing = panel.window_list
            point = listing.viewport().mapFromGlobal(pos)
            item = (listing.itemAt(point) if listing.isVisible()
                    and listing.viewport().rect().contains(point) else None)
            target = panel._resolve_window(item)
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
            anim.setCurrentTime(anim.duration())
    guard = getattr(window, '_layout_drop_guard', None)
    if guard is None:
        guard = window._layout_drop_guard = QTimer(window)
        guard.setSingleShot(True)
    guard.start(180)
