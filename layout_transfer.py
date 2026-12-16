"""Move live tab services with their terminals without restarting workers."""
from contextlib import contextmanager

from i18n import t
from drag_feedback import restore_zoom


def move(terms, window, index=None):
    # None as the window means a brand new desktop window. A fresh token
    # represents a new tab, independent of any index shifts during the move.
    page = window.tab_widget.widget(index) if index is not None else object()
    return {term: (window, page) for term in terms}


def _plan(destinations):
    """Preflight final ownership, including both directions of swaps and undo."""
    windows = {term._owner_window for term in destinations}
    windows.update(w for w, _ in destinations.values() if w is not None)
    recordings, services = [], []
    record_targets, api_targets = set(), set()
    for w in windows:
        term = w._recording_terminal
        if term is not None:
            dest = destinations.get(term, (w, None))[0]
            if dest in record_targets:
                return 'tab.record_conflict', None
            record_targets.add(dest)
            if term in destinations:
                recordings.append((w, term, w.session_manager.current_session))
        manager = w.openai_server_manager
        for i, server in manager.servers.items():
            term = server.bridge.terminal
            page = w.tab_widget.widget(i)
            dest = destinations.get(term, (w, page))
            if dest in api_targets:
                return 'tab.api_conflict', None
            api_targets.add(dest)
            if dest != (w, page):
                services.append((w, i, term, server, manager.get_port(i),
                                 w.api_server_clear_after_query.get(i, False)))

    return None, (windows, recordings, services)


def preview_error(src, index, pane, hit, swap):
    from pane_layout import protected
    if hit and hit[1] == 'stay':
        return None
    if not swap:
        if pane is not None and protected(pane.parentWidget()):
            return 'pane.unlock_first'
        if hit and hit[1] in ('split', 'pane'):
            group = hit[2][0].parentWidget() if hit[1] == 'pane' else hit[0].tab_widget.currentWidget()
            if protected(group) or (pane is None and protected(src.tab_widget.widget(index), subtree=True)):
                return 'pane.unlock_first'
    if not hit:
        return None
    dst, kind, zone = hit
    if not (src._recording_terminal or src.openai_server_manager.servers or swap):
        return None
    if src is dst and kind not in ('split', 'pane'):
        return None
    terms = [pane] if pane is not None else src.tab_terminals[index]
    target_index = dst.tab_widget.currentIndex() if kind in ('split', 'pane') else None
    destinations = move(terms, dst, target_index)
    if swap and kind == 'pane':
        destinations.update(move([zone[0]], src, index))
    return _plan(destinations)[0]


@contextmanager
def protect(destinations):
    error, plan = _plan(destinations)
    if error:
        yield error
        return
    windows, recordings, services = plan
    for w in windows:
        restore_zoom(w)
    for w, term, session in recordings:
        for i, recorded in w.tab_sessions.items():
            if recorded is session:
                w.tab_sessions[i] = None
        term._flush_output_buffer()
        w._recording_terminal = None
        w.auto_save_timer.stop()
    for w, i, *_ in services:
        w.openai_server_manager.take_live(i)
        w.api_server_clear_after_query.pop(i, None)
        w._set_tab_api_prefix(i, '')
    try:
        yield None
    finally:
        # Resolve actual owners after reparenting. Also covers failed construction
        # where the original window has taken its page back.
        for w, i, term, server, port, clear in services:
            owner = term._owner_window
            index = owner._find_tab_of_terminal_widget(term)
            if index < 0:
                owner, index = w, i
            owner.openai_server_manager.adopt_live(index, server, port)
            owner.api_server_clear_after_query[index] = clear
            owner._set_tab_api_prefix(index, f'[API:{port}] ')
        if recordings:
            # Transfer the writer too, so an in-flight autosave cannot overwrite
            # newer entries. Each window continues to own exactly one manager.
            # A drop or its inverse can involve at most two windows.
            src, term, _ = recordings[0]
            dst = term._owner_window
            src.session_manager, dst.session_manager = dst.session_manager, src.session_manager
            for w, term, session in recordings:
                owner = term._owner_window
                for candidate in windows | {owner}:
                    for i, recorded in candidate.tab_sessions.items():
                        if recorded is session:
                            candidate.tab_sessions[i] = None
                owner.tab_sessions[owner._find_tab_of_terminal_widget(term)] = session
                owner._recording_terminal = term
                owner.auto_save_timer.start(30000)
            for w in windows | {dst}:
                w._update_recording_ui()


def conflict(window, key):
    window.statusbar.showMessage(t(key), 5500)
