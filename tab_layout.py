"""Data-only snapshots for reopening tabs and explicitly saved workspaces."""
import os
import threading
import time
from collections import deque
from concurrent.futures import Future

from PyQt6.QtCore import Qt, QTimer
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


# Avoid executor shutdown joins on unreachable network mounts. In-flight
# checks are shared by all windows, and late replies never update stale UI.
_probes = {}
_slots = threading.BoundedSemaphore(4)


def _probe(path, future):
    try:
        exists = os.path.isdir(path)
    except (ValueError, OSError, TypeError):
        exists = False
    finally:
        _slots.release()
    # A delayed Qt timer may observe replies from both sides of its deadline.
    # Each subscriber has its own deadline for the shared probe.
    future.set_result((exists, time.monotonic()))


def check_paths(owner, paths, done, *, timeout=2.0, priority_groups=None):
    pending = deque(dict.fromkeys(paths))
    running = {}
    results = {}
    started = time.monotonic()
    deadline = started + timeout
    fallback_at = None
    timer = QTimer(owner)
    timer.setInterval(10)

    def poll():
        nonlocal fallback_at
        for path, future in list(_probes.items()):
            if future.done():
                del _probes[path]
        for path, future in list(running.items()):
            if future.done():
                exists, completed = future.result()
                if completed <= deadline:
                    results[path] = exists
                del running[path]
        if priority_groups:
            # Give the newest candidate a head start. A stale older mount
            # must not delay opening a valid tab.
            pending.clear()
            for group in priority_groups:
                if any(results.get(path) is False for path in group):
                    continue
                pending.extend(dict.fromkeys(path for path in group if path not in results and path not in running))
                if not pending and all(results.get(path) for path in group):
                    running.clear()
                elif fallback_at is not None and time.monotonic() >= fallback_at:
                    # Prepare fallbacks while a more recent mount is stalled.
                    pending.extend(dict.fromkeys(p for g in priority_groups for p in g
                                                 if p not in results and p not in running and p not in pending))
                break
        while pending and time.monotonic() < deadline:
            path = pending[0]
            if path not in _probes:
                if not _slots.acquire(blocking=False):
                    break
                future = _probes[path] = Future()
                threading.Thread(target=_probe, args=(path, future), daemon=True,
                                 name='layout-directory').start()
            running[path] = _probes[path]
            if priority_groups and fallback_at is None:
                # A blocked GUI can deliver the first timer tick late. Count
                # the head start from dispatch, keeping the original deadline.
                now = time.monotonic()
                fallback_at = now + min(.1, (deadline - now) / 2)
            pending.popleft()
        if (running or pending) and time.monotonic() < deadline:
            return
        timer.stop()
        timer.deleteLater()
        if not getattr(owner, '_closing_in_progress', False):
            done(results)  # absent paths timed out

    timer.timeout.connect(poll)
    timer.start()
    return timer


def check_tabs(window, tabs, callback, *, first_available=False):
    if getattr(window, '_checking_layout', False):
        return
    paths = [[pane['cwd'] for pane in leaves(tab['tree'])] for tab in tabs]
    window._checking_layout = True
    window.statusbar.showMessage(t('layout.checking'))

    def checked(results):
        window._checking_layout = False
        window.statusbar.clearMessage()
        missing = None
        for tab, group in zip(tabs, paths):
            bad = next((path for path in group if not results.get(path)), None)
            if bad is None and first_available:
                callback(tab)
                return
            missing = missing or bad
        if missing:
            key = 'layout.missing' if missing in results else 'layout.timeout'
            window.statusbar.showMessage(f"{t(key)} — {missing}", 8000)
        elif not first_available:
            callback()

    check_paths(window, (p for group in paths for p in group), checked,
                priority_groups=paths if first_available else None)


def open_tab(window, tab, *, pending=None):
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
    # The directory probe already completed. Don't repeat it in currentChanged.
    window._validated_tab_dir = info['cwd']
    try:
        index = window._add_new_tab(external_splitter=page,
                                    external_terminals=[term for term, _ in panes],
                                    tab_name=tab['name'], tab_cwd=info['cwd'])
    finally:
        window._validated_tab_dir = None
    for splitter, sizes in splitters:
        if any(sizes):
            splitter.setSizes(sizes)
    window.active_terminal = selected
    selected.setFocus()
    if pending is not None:
        pending.extend(panes)
        return index
    for term, node in panes:
        term.start_process([get_terminal_shell()], cwd=node['cwd'],
                           preset_commands=(node['command'],) if node.get('command') else ())
    return index
