"""One short-lived layout undo. Only live terminal widgets are moved."""
from dataclasses import dataclass

from PyQt6 import sip
from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtWidgets import QApplication, QPushButton, QSplitter

from drag_feedback import prepare_drop
from i18n import t


@dataclass
class Branch:
    axis: Qt.Orientation
    sizes: list
    children: list

    @staticmethod
    def capture(widget):
        if not isinstance(widget, QSplitter):
            return widget
        return Branch(widget.orientation(), widget.sizes(),
                      [Branch.capture(widget.widget(i)) for i in range(widget.count())])

    def shape(self):
        return (self.axis, tuple(c.shape() if isinstance(c, Branch) else c for c in self.children))

    def build(self, window, sizes):
        splitter = window._styled_splitter(self.axis)
        for child in self.children:
            splitter.addWidget(child.build(window, sizes) if isinstance(child, Branch) else child)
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

    @classmethod
    def capture(cls, window, i):
        page = window.tab_widget.widget(i)
        attrs = {k: getattr(page, k) for k in ('_translated_title', '_custom_tab_name', '_stopped_suffix')
                 if hasattr(page, k)}
        return cls(Branch.capture(page), list(window.tab_terminals[i]), window.tab_widget.tabText(i),
                   window.tab_cwds.get(i), window.tab_sessions.get(i), attrs)


def shapes(window):
    return tuple(Branch.capture(window.tab_widget.widget(i)).shape()
                 for i in range(window.tab_widget.count()))


def dismiss(window=None):
    app = QApplication.instance()
    undo = getattr(app, '_layout_undo', None)
    if undo and (window is None or window in undo.after):
        undo.clear()


class LayoutUndo:
    def __init__(self, source, target, original_page, focus):
        self.source = source
        self.geometry = source.saveGeometry()
        self.before = {}
        self.selected = {}
        self.focus = focus
        for w in dict.fromkeys((source, target)):
            self.before[w] = [Page.capture(w, i) for i in range(w.tab_widget.count())]
            self.selected[w] = (w.tab_widget.indexOf(original_page) if w is source
                                else w.tab_widget.currentIndex())
        self.after = {}
        self.parked = False
        self.button = None

    def offer(self, target):
        self.after = {w: shapes(w) for w in (*self.before, target)}
        original = {term for pages in self.before.values() for page in pages for term in page.terms}
        current = {term for w in self.after for terms in w.tab_terminals.values() for term in terms}
        if current != original:
            return
        if (all(self.after[w] == tuple(p.tree.shape() for p in pages)
                for w, pages in self.before.items()) and self.source.saveGeometry() == self.geometry):
            return
        if not self.source.tab_widget.count():
            self.parked = True
            self.source.hide()
        self.button = QPushButton('↶  ' + t('tab.undo_drag'), target.statusbar)
        self.button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.button.clicked.connect(self.restore)
        target.statusbar.addPermanentWidget(self.button)
        self.button.show()
        timer = QTimer(self.button)
        timer.setSingleShot(True)
        timer.timeout.connect(self.clear)
        timer.start(8000)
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
        # Check every window before moving a single pane. A new tab, closed
        # pane or changed ownership invalidates the entire operation.
        for w, expected in self.after.items():
            if (sip.isdeleted(w) or w._closing_in_progress or w._force_closing or shapes(w) != expected
                    or any(w.openai_server_manager.is_running(i) for i in range(len(expected)))):
                self.clear()
                return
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
                    for attr, value in page.attrs.items():
                        setattr(root, attr, value)
                    index = w._add_new_tab(external_splitter=root, external_terminals=page.terms,
                                           external_session=page.session, tab_name=page.title, tab_cwd=page.cwd)
                    for splitter, proportions in reversed(sizes):
                        if sum(proportions):
                            splitter.setSizes(proportions)
                    w._refresh_pane_handles(index)
                else:
                    index = w.tab_widget.indexOf(existing)
                if index != i:
                    w.tab_widget.tabBar().moveTab(index, i)
            w.tab_widget.setCurrentIndex(self.selected[w])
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
