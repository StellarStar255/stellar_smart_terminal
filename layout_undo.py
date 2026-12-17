"""Bounded layout history with a short-lived status button. Only live terminal widgets are moved."""
import logging
from collections import deque
from datetime import datetime
from dataclasses import dataclass

from PyQt6 import sip
from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtWidgets import QApplication, QPushButton, QSplitter

import layout_transfer
from drag_feedback import prepare_drop
from i18n import t

logger = logging.getLogger(__name__)


@dataclass
class Branch:
    axis: Qt.Orientation
    sizes: list
    children: list
    fixed: tuple = ()
    locked: bool = False

    @staticmethod
    def capture(widget):
        if not isinstance(widget, QSplitter):
            return widget
        from pane_layout import fixed_indices
        return Branch(widget.orientation(), getattr(widget, '_unzoomed_sizes', None) or widget.sizes(),
                      [Branch.capture(widget.widget(i)) for i in range(widget.count())],
                      fixed_indices(widget), getattr(widget, '_pane_sizes_locked', False))

    def geometry(self):
        return dict(vertical=self.axis == Qt.Orientation.Vertical, sizes=self.sizes,
                    children=[c.geometry() if isinstance(c, Branch) else None for c in self.children])

    def shape(self):
        return (self.axis, tuple(c.shape() if isinstance(c, Branch) else c for c in self.children))

    def restore_locks(self, root):
        from pane_layout import set_fixed
        set_fixed(root, self.fixed)
        root._pane_sizes_locked = self.locked

    def resize(self, root):
        self.restore_locks(root)
        if sum(self.sizes):
            root.setSizes(self.sizes)
        for i, child in enumerate(self.children):
            if isinstance(child, Branch):
                child.resize(root.widget(i))

    def build(self, window, sizes):
        splitter = window._styled_splitter(self.axis)
        for child in self.children:
            splitter.addWidget(child.build(window, sizes) if isinstance(child, Branch) else child)
        self.restore_locks(splitter)
        sizes.append((splitter, self.sizes))
        return splitter


@dataclass
class Page:
    tree: Branch
    terms: list
    title: str
    cwd: str
    session: object
    attrs: dict
    identity: object

    @classmethod
    def capture(cls, window, i):
        page = window.tab_widget.widget(i)
        if not hasattr(page, '_layout_identity'):
            page._layout_identity = object()
        attrs = {k: getattr(page, k) for k in ('_translated_title', '_custom_tab_name', '_stopped_suffix')
                 if hasattr(page, k)}
        return cls(Branch.capture(page), list(window.tab_terminals[i]),
                   window.tab_widget.tabText(i).removeprefix(getattr(page, "_api_title_prefix", "") or ""),
                   window.tab_cwds.get(i), window.tab_sessions.get(i), attrs, page._layout_identity)


def shapes(window):
    return tuple(Branch.capture(window.tab_widget.widget(i)).shape()
                 for i in range(window.tab_widget.count()))


def dismiss(window=None):
    app = QApplication.instance()
    undo = getattr(app, '_layout_undo', None)
    if undo and (window is None or window in undo.after):
        undo.clear()


def stacks():
    app = QApplication.instance()
    if not hasattr(app, '_layout_stacks'):
        app._layout_stacks = deque(maxlen=5), deque(maxlen=5)
    return app._layout_stacks


def forget(window):
    if getattr(window, '_layout_retired', False):
        return
    for stack in stacks():
        for entry in list(stack):
            if window in entry.after:
                stack.remove(entry)


class RecoveryError(RuntimeError):
    """The inverse of an interrupted layout change could not be applied."""


def replay(window, redo=False, *, chain=False):
    history, opposite = stacks()[::(-1 if redo else 1)]
    if not history:
        window.statusbar.showMessage(t('pane.no_history'), 2500)
        return
    entry = history[-1]
    if window not in entry.after:
        window.statusbar.showMessage(t('pane.other_window'), 3000)
        return
    dismiss()
    if not entry.valid():
        history.pop()
        window.statusbar.showMessage(t('tab.undo_stale'), 4000)
        return
    entry.reopen()
    inverse = LayoutUndo(entry.target, entry.source, entry.target.tab_widget.currentWidget(),
                         entry.target.active_terminal)
    inverse.before = {w: pages for w, pages in inverse.before.items() if pages}
    inverse.resized = entry.resized
    inverse.operation, inverse.when = entry.operation, entry.when
    try:
        if not entry.apply_changes():
            return False
        inverse.record(entry.source)
    except Exception:
        # A step can raise after the splitter tree has already changed.
        # Rebuild its starting layout before undoing any completed steps.
        logger.exception('Layout change interrupted')
        try:
            inverse.record(entry.source)
            if not inverse.apply_changes():
                raise RecoveryError
        except Exception as exc:
            window.statusbar.showMessage(t('pane.rollback_failed'), 6000)
            if chain:
                raise RecoveryError from exc
            return False
        window.statusbar.showMessage(t('pane.rolled_back'), 5000)
        return False
    history.pop()
    opposite.append(inverse)
    return True


def history_error(window, pending):
    """Validate every proposed layout, including services that move in earlier steps."""
    expected = {}
    for entry in pending:
        if window not in entry.after:
            return 'pane.other_window'
        for w, after in entry.after.items():
            if w not in expected:
                if getattr(w, '_layout_retired', False):
                    expected[w] = ()
                elif sip.isdeleted(w) or w._closing_in_progress or w._force_closing:
                    return 'pane.closed_target'
                else:
                    expected[w] = shapes(w)
            if expected[w] != after:
                return 'tab.undo_stale'
            expected[w] = tuple(page.tree.shape() for page in entry.before.get(w, []))

            writers = 0
            for page in entry.before.get(w, []):
                servers = 0
                for term in page.terms:
                    if sip.isdeleted(term):
                        return 'tab.undo_stale'
                    owner = term._owner_window
                    writers += owner._recording_terminal is term
                    servers += any(s.bridge.terminal is term for s in owner.openai_server_manager.servers.values())
                if servers > 1:
                    return 'tab.api_conflict'
            if writers > 1:
                return 'tab.record_conflict'
    return None


def restore_to(window, redo, selected):
    """Preflight the entire chain and reverse completed steps if a later step fails."""
    history = stacks()[int(redo)]
    pending = list(reversed(history))
    if selected not in pending:
        window.statusbar.showMessage(t('tab.undo_stale'), 4000)
        return False
    pending = pending[:pending.index(selected)+1]
    error = history_error(window, pending)
    if error:
        window.statusbar.showMessage(t(error), 4000)
        return False

    saved = [list(stack) for stack in stacks()]
    completed = 0
    try:
        for entry in pending:
            if not history or history[-1] is not entry or not replay(window, redo, chain=True):
                break
            completed += 1
        else:
            return True
    except RecoveryError:
        return False
    except Exception:
        logger.exception('Layout history replay interrupted')

    try:
        for _ in range(completed):
            if not replay(window, not redo):
                window.statusbar.showMessage(t('pane.rollback_failed'), 6000)
                return False
        for stack, entries in zip(stacks(), saved):
            stack.clear()
            stack.extend(entries)
        window.statusbar.showMessage(t('pane.rolled_back'), 5000)
    except Exception:
        logger.exception('Layout history rollback interrupted')
        window.statusbar.showMessage(t('pane.rollback_failed'), 6000)
    return False


class UndoButton(QPushButton):
    def __init__(self, parent, expire):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.setTimerType(Qt.TimerType.PreciseTimer)
        self.deadline.timeout.connect(expire)
        self.deadline.start(8000)
        self.pulse = QTimer(self)
        self.pulse.timeout.connect(self.refresh)
        self.pulse.start(200)
        self.refresh()

    def refresh(self):
        if self.deadline.isActive():
            seconds = (self.deadline.remainingTime() + 999) // 1000
            self.setText(f"↶  {t('tab.undo_drag')}  ·  {seconds}")

    def enterEvent(self, event):
        super().enterEvent(event)
        if self.deadline.isActive():
            self.remaining = max(1, self.deadline.remainingTime())
            self.deadline.stop()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        if not self.deadline.isActive() and hasattr(self, 'remaining'):
            self.deadline.start(self.remaining)


class LayoutUndo:
    def __init__(self, source, target, original_page, focus):
        self.source = source
        self.geometry = source.saveGeometry()
        self.before = {}
        self.selected = {}
        self.focus = focus
        self.target_focus = target.active_terminal if target is not source else None
        for w in dict.fromkeys((source, target)):
            self.before[w] = [Page.capture(w, i) for i in range(w.tab_widget.count())]
            self.selected[w] = (w.tab_widget.indexOf(original_page) if w is source
                                else w.tab_widget.currentIndex())
        self.after = {}
        self.parked = False
        self.button = None
        self.resized = None
        self.when = datetime.now().strftime('%H:%M:%S')
        self.operation = 'move'

    def record(self, target):
        from pane_layout import snapshot
        pages = self.before.get(self.source, [])
        index = self.selected.get(self.source, -1)
        page = pages[index] if 0 <= index < len(pages) else None
        self.preview = (page.tree.geometry() if page else None,
                        snapshot(target.tab_widget.currentWidget()), page.title if page else '')
        self.target = target
        self.after = {w: shapes(w) for w in (*self.before, target)}
        self.names = {(w, i): w._editable_tab_title(i)
                      for w in self.after for i in range(w.tab_widget.count())}

    def offer(self, target, *, resized=False, operation='move'):
        self.operation = operation
        self.record(target)
        original = {term for pages in self.before.values() for page in pages for term in page.terms}
        current = {term for w in self.after for terms in w.tab_terminals.values() for term in terms}
        if current != original:
            return
        if resized:
            index = self.selected[self.source]
            page = self.before[self.source][index]
            self.resized = page.identity
            resized = page.tree != Branch.capture(self.source.tab_widget.widget(index))
        if (not resized and all(self.after[w] == tuple(p.tree.shape() for p in pages)
                for w, pages in self.before.items()) and self.source.saveGeometry() == self.geometry):
            return
        dismiss()
        undo, redo = stacks()
        undo.append(self)
        from pane_layout import remember
        remember(target)
        redo.clear()
        if not self.source.tab_widget.count():
            self.parked = True
            self.source.hide()
        self.button = UndoButton(target.statusbar, self.clear)
        self.button.clicked.connect(self.restore)
        target.statusbar.addPermanentWidget(self.button)
        self.button.show()
        QApplication.instance()._layout_undo = self

    def clear(self):
        app = QApplication.instance()
        if getattr(app, '_layout_undo', None) is self:
            app._layout_undo = None
        if self.button is not None and not sip.isdeleted(self.button):
            self.button.hide()
            self.button.deleteLater()
        self.button = None
        if self.parked and not sip.isdeleted(self.source):
            self.parked = False
            if not self.source.tab_widget.count() and not self.source._closing_in_progress:
                self.source._close_emptied_window()

    def restore(self):
        if getattr(QApplication.instance(), '_layout_undo', None) is not self:
            return
        replay(self.target)

    def valid(self):
        for w, expected in self.after.items():
            if not expected and getattr(w, '_layout_retired', False):
                continue
            if sip.isdeleted(w) or w._closing_in_progress or w._force_closing or shapes(w) != expected:
                return False
        return True

    def reopen(self):
        # An emptied window is actually closed after the toast expires. Rebuild
        # just its frame on demand, never keep invisible windows alive for redo.
        if self.after[self.source] or not getattr(self.source, '_layout_retired', False):
            return
        old = self.source
        fresh = type(self.target)(initial_tab_data={'empty_layout': True})
        for stack in stacks():
            for item in stack:
                for mapping in (item.before, item.selected, item.after):
                    if old in mapping:
                        mapping[fresh] = mapping.pop(old)
                item.names = {(fresh if w is old else w, i): name for (w, i), name in item.names.items()}
                if item.source is old:
                    item.source = fresh
                if item.target is old:
                    item.target = fresh

    def apply_changes(self):
        # Carry later renames with their tab. A merged page belongs to the
        # receiving tab, never copy the same name onto both restored tabs.
        for (w, i), title in self.names.items():
            if w._editable_tab_title(i) == title:
                continue
            current = Page.capture(w, i)
            for pages in self.before.values():
                for page in pages:
                    if page.identity is current.identity:
                        page.title, page.attrs = current.title, current.attrs
        destinations = {}
        for w, pages in self.before.items():
            for page in pages:
                if page.tree.shape() not in self.after[w]:
                    destinations.update(layout_transfer.move(page.terms, w))
        with layout_transfer.protect(destinations) as error:
            if error:
                self.notice(error)
                return False
            self._apply()
        return True

    def notice(self, key):
        window = self.target
        self.clear()
        if not sip.isdeleted(window):
            layout_transfer.conflict(window, key)

    def _apply(self):
        self.parked = False
        self.clear()
        # Keep unchanged pages intact, including their signals and sessions.
        kept = {}
        obsolete = []
        for w, expected in self.after.items():
            prepare_drop(w)
            wanted = {p.tree.shape() for p in self.before.get(w, [])}
            for i in reversed(range(len(expected))):
                if expected[i] in wanted:
                    kept[w, expected[i]] = w.tab_widget.widget(i)
                else:
                    taken = w._take_tab_out(i)
                    obsolete.append(taken['splitter'])
        for w, pages in self.before.items():
            for i, page in enumerate(pages):
                existing = kept.get((w, page.tree.shape()))
                if existing is None:
                    sizes = []
                    root = page.tree.build(w, sizes)
                    root._layout_identity = page.identity
                    for attr, value in page.attrs.items():
                        setattr(root, attr, value)
                    index = w._add_new_tab(external_splitter=root, external_terminals=page.terms,
                                           external_session=page.session if not getattr(page.session, 'end_time', None) else None,
                                           tab_name=page.title, tab_cwd=page.cwd)
                    for splitter, proportions in reversed(sizes):
                        if sum(proportions):
                            splitter.setSizes(proportions)
                    w._refresh_pane_handles(index)
                else:
                    if page.identity is self.resized:
                        page.tree.resize(existing)
                        from pane_layout import refresh_locks
                        refresh_locks(existing)
                    index = w.tab_widget.indexOf(existing)
                if index != i:
                    w.tab_widget.tabBar().moveTab(index, i)
            selected = self.selected[w]
            if w is not self.source and self.target_focus in w.tab_terminals.get(selected, ()):
                # A second split window also needs its original input target
                # when the user switches back to it after undo.
                w._focus_terminal_tab(selected, preferred=self.target_focus)
            else:
                w.tab_widget.setCurrentIndex(selected)
            w._checkpoint_workspace()
        for splitter in obsolete:
            splitter.deleteLater()
        for w in self.after.keys() - self.before.keys():
            if not w.tab_widget.count():
                w._close_emptied_window()
        if self.source.saveGeometry() != self.geometry:
            self.source.restoreGeometry(self.geometry)
        self.source.show()
        self.source.raise_()
        self.source.activateWindow()
        if self.focus is not None and not sip.isdeleted(self.focus) and self.focus.isVisible():
            self.focus.setFocus()
