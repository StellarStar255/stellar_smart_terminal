"""Clicking a navigator hands keyboard input to the destination's active pane."""
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt, QTimer
from PyQt6.QtGui import QCursor, QKeySequence
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QWidget
from main_window import MainWindow
from window_navigator import WindowNavigatorPanel

_APP = None


def press_cmd_shift_arrow(widget, key):
    if QApplication.platformName() != "cocoa":
        QTest.keyClick(widget, key, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        return
    import objc
    from AppKit import (NSApp, NSEvent, NSEventModifierFlagCommand, NSEventModifierFlagShift,
                        NSEventTypeKeyDown, NSEventTypeKeyUp)

    view = objc.objc_object(c_void_p=int(widget.window().winId()))
    window_number = view.window().windowNumber()
    char, code = {
        Qt.Key.Key_Up: ("\uf700", 126), Qt.Key.Key_Down: ("\uf701", 125),
        Qt.Key.Key_Left: ("\uf702", 123), Qt.Key.Key_Right: ("\uf703", 124),
    }[key]
    for kind in (NSEventTypeKeyDown, NSEventTypeKeyUp):
        event = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
            kind, (0, 0), NSEventModifierFlagCommand | NSEventModifierFlagShift,
            0, window_number, None, char, char, False, code)
        NSApp.postEvent_atStart_(event, False)
    QTest.qWait(30)


def wait_for_search_restoration(nav):
    for _ in range(50):
        if not nav.search_active:
            return
        QTest.qWait(10)
    assert not nav.search_active


def wait_for_search_completion(nav):
    # Focus can arrive before the callback that confirms activation.
    for _ in range(350):
        if nav._pending_search is None:
            return
        QTest.qWait(10)
    assert nav._pending_search is None


def wait_for_activated_terminal(widget):
    # On Windows the focus widget can change before ActivationChange updates
    # activeWindow() and the navigator. Do not inject the next key mid-event.
    app = QApplication.instance()
    target = widget.window()
    for _ in range(200):
        if app.activeWindow() is target and app.focusWidget() is widget:
            return
        QTest.qWait(10)
    assert app.activeWindow() is target
    assert app.focusWidget() is widget


def test_cmd_shift_next_cycle_uses_action_owner_during_activation(windows, monkeypatch):
    app, (first, second) = windows
    third = MainWindow()
    try:
        third.show()
        app.processEvents()
        nav = MainWindow._iter_navigators()[0]
        monkeypatch.setattr(nav, '_ordered_main_windows', lambda _: [first, second, third])
        # An instance patch leaves a bound method shadowing later class patches.
        monkeypatch.setattr(QApplication, 'activeWindow', staticmethod(lambda: first))
        activate = Mock()
        monkeypatch.setattr(WindowNavigatorPanel, '_activate_window', activate)
        monkeypatch.setattr(WindowNavigatorPanel, '_focus_window_terminal', Mock())
        second.shortcut_actions['next_window'].trigger()
        activate.assert_called_once_with(third)
        second.shortcut_actions['prev_window'].trigger()
        activate.assert_called_with(first)
    finally:
        third._force_closing = True
        third.close()
        third.deleteLater()


def test_cmd_shift_arrows_cycle_windows_from_terminal(windows, activate_test_window):
    _, (first, second) = windows
    third = MainWindow()
    try:
        third.show()
        for window in (first, third, second):
            activate_test_window(window)
            window.terminal.setFocus()
            wait_for_activated_terminal(window.terminal)
        press_cmd_shift_arrow(second.terminal, Qt.Key.Key_Up)
        wait_for_activated_terminal(first.terminal)
        press_cmd_shift_arrow(first.terminal, Qt.Key.Key_Up)
        wait_for_activated_terminal(third.terminal)
        press_cmd_shift_arrow(third.terminal, Qt.Key.Key_Down)
        wait_for_activated_terminal(first.terminal)
    finally:
        third._force_closing = True
        third.close()
        third.deleteLater()


def test_arrow_shortcut_activates_window_during_minimize_transition(windows, activate_test_window):
    app, (first, second) = windows
    if app.platformName() != "cocoa":
        pytest.skip("Cocoa Dock transition")
    for window in (first, second):
        activate_test_window(window)
        window.terminal.setFocus()
        wait_for_activated_terminal(window.terminal)

    shortcut = QSignalSpy(first.shortcut_actions["next_window"].triggered)
    for attempt in range(4):
        second.showMinimized()
        assert second.isMinimized()
        first.raise_()
        first.activateWindow()
        assert QTest.qWaitForWindowActive(first)
        wait_for_activated_terminal(first.terminal)
        assert first._native_ns_window().isKeyWindow()
        assert second in first.nav_panel._ordered_main_windows(app)
        press_cmd_shift_arrow(first.terminal, Qt.Key.Key_Down)
        assert len(shortcut) == attempt + 1
        assert QTest.qWaitForWindowActive(second, 2000), (
            attempt + 1, second.isMinimized(), second._native_ns_window().isVisible(),
            second._native_ns_window().isMiniaturized(),
        )
        wait_for_activated_terminal(second.terminal)
        assert app.activeWindow() is second
        assert second._native_ns_window().isKeyWindow()
        assert not second.isMinimized()


@pytest.mark.parametrize("qt_still_minimized", [True, False])
def test_arrow_shortcut_waits_for_appkit_minimize(qt_still_minimized, monkeypatch):
    global _APP
    _APP = QApplication.instance() or QApplication([])
    target = QWidget()
    request = object()
    app = Mock(_navigator_activation_request=request)
    app.applicationState.return_value = Qt.ApplicationState.ApplicationActive
    app.activeModalWidget.return_value = None
    timers = []
    monkeypatch.setattr(QTimer, 'singleShot', lambda _delay, callback: timers.append(callback))
    native = Mock()
    native.isVisible.return_value = True
    native.isMiniaturized.return_value = False
    state = Mock(return_value=True)
    maximized = Qt.WindowState.WindowMaximized
    set_state = Mock()
    activate = Mock()
    monkeypatch.setattr(target, 'isVisible', lambda: True)
    monkeypatch.setattr(target, 'isMinimized', state)
    monkeypatch.setattr(target, 'windowState', lambda: maximized | Qt.WindowState.WindowMinimized)
    monkeypatch.setattr(target, 'setWindowState', set_state)
    monkeypatch.setattr(target, 'raise_', Mock())
    monkeypatch.setattr(target, 'activateWindow', activate)
    monkeypatch.setattr(target, '_native_ns_window', lambda: native, raising=False)

    WindowNavigatorPanel._activate_after_dock_restore(app, target, request)
    timers.pop(0)()
    set_state.assert_not_called()
    activate.assert_not_called()

    state.return_value = qt_still_minimized
    native.isVisible.return_value = False
    native.isMiniaturized.return_value = True
    timers.pop(0)()
    activate.assert_not_called()
    if qt_still_minimized:
        set_state.assert_called_once_with(maximized)
        native.deminiaturize_.assert_not_called()
    else:
        set_state.assert_not_called()
        native.deminiaturize_.assert_called_once_with(None)

    state.return_value = False
    native.isMiniaturized.return_value = False
    timers.pop(0)()
    activate.assert_not_called()
    native.isVisible.return_value = True
    timers.pop(0)()
    activate.assert_called_once_with()

    # A later user minimize must not be undone by the earlier activation.
    state.return_value = True
    native.isMiniaturized.return_value = True
    timers.pop(0)()
    assert not timers
    activate.assert_called_once_with()


def test_arrow_shortcut_accepts_delayed_search_activation_only_from_origin(monkeypatch):
    request = object()
    app = Mock(_navigator_activation_request=request)
    app.applicationState.return_value = Qt.ApplicationState.ApplicationActive
    app.activeModalWidget.return_value = None
    panel = Mock(spec=WindowNavigatorPanel)
    origin = Mock(return_value=panel)
    monkeypatch.setattr(WindowNavigatorPanel, "_floating_search_key_origin", origin)
    pending = Mock()
    monkeypatch.setattr("window_navigator._restore_from_dock", pending)
    WindowNavigatorPanel._activate_after_dock_restore(app, Mock(), request)
    is_current = pending.call_args.args[1]
    origin.return_value = None
    app.activeWindow.return_value = panel
    assert is_current()
    app.activeWindow.return_value = Mock(spec=WindowNavigatorPanel)
    assert not is_current()
    app.activeWindow.return_value = panel
    app._navigator_activation_request = object()
    assert not is_current()


@pytest.mark.parametrize("sort_mode", ["manual", "name"])
def test_arrow_shortcuts_follow_floating_navigator_order(windows, activate_test_window, monkeypatch, sort_mode):
    app, (first, second) = windows
    third, fourth = MainWindow(), MainWindow()
    nav = None
    try:
        for window, title in zip((first, second, third, fourth), ("Alpha", "Bravo", "Delta", "Charlie")):
            window.setWindowTitle(title)
            window.show()
        second._open_floating_navigator(wait_for_visit=False)
        nav = MainWindow._global_window_navigator
        monkeypatch.setattr(nav, "_save_navigator_config", lambda: None)
        displayed = (first, second, fourth, third)
        nav._sort_mode = sort_mode
        nav._persisted_order = [w._workspace_id for w in displayed] if sort_mode == "manual" else []
        nav._broadcast_sort_state()
        assert [nav._resolve_window(nav.window_list.item(i)) for i in range(nav.window_list.count())] == list(displayed)
        for window in (first, third, fourth, second):
            activate_test_window(window)
            window.terminal.setFocus()
            wait_for_activated_terminal(window.terminal)
        current = second
        for key, target in (
            (Qt.Key.Key_Down, fourth),
            (Qt.Key.Key_Down, third),
            (Qt.Key.Key_Down, first),
            (Qt.Key.Key_Up, third),
            (Qt.Key.Key_Up, fourth),
            (Qt.Key.Key_Up, second),
        ):
            press_cmd_shift_arrow(current.terminal, key)
            wait_for_activated_terminal(target.terminal)
            assert app.activeWindow() is target
            assert nav._resolve_window(nav.window_list.currentItem()) is target
            current = target
    finally:
        if nav is not None:
            nav.close()
        for window in (third, fourth):
            window._force_closing = True
            window.close()
            window.deleteLater()


def test_cmd_shift_horizontal_arrows_cycle_terminal_tabs(windows, activate_test_window):
    _, (window, other) = windows
    window._add_new_tab()
    window._add_new_tab()
    activate_test_window(window)
    window.tab_widget.setCurrentIndex(1)
    window.terminal.setFocus()
    for key, index in ((Qt.Key.Key_Left, 0), (Qt.Key.Key_Left, 2), (Qt.Key.Key_Right, 0)):
        press_cmd_shift_arrow(window.terminal, key)
        for _ in range(40):
            if window.tab_widget.currentIndex() == index:
                break
            QTest.qWait(10)
        assert window.tab_widget.currentIndex() == index
        assert QApplication.activeWindow() is window
        assert other.tab_widget.count() == 1
        wait_for_keyboard_focus(window.terminal)


def test_cmd_shift_arrow_round_trip_keeps_each_tabs_active_split(windows, activate_test_window, monkeypatch):
    from terminal_widget import TerminalWidget
    monkeypatch.setattr(TerminalWidget, 'start_process', lambda *args, **kwargs: None)
    app, (window, _) = windows
    activate_test_window(window)
    panes = []
    for index in range(3):
        if index:
            window._add_new_tab()
        window._split_current_tab()
        window._split_vertical_current_terminal()
        chosen = window.tab_terminals[index][1 + index % 2]
        chosen.setFocus()
        wait_for_keyboard_focus(chosen)
        panes.append(chosen)
    for key, step in ((Qt.Key.Key_Left, -1), (Qt.Key.Key_Right, 1)):
        for _ in range(9):
            expected = (window.tab_widget.currentIndex() + step) % 3
            press_cmd_shift_arrow(app.focusWidget(), key)
            # Cocoa posts native menu actions asynchronously.
            for _ in range(40):
                if window.tab_widget.currentIndex() == expected:
                    break
                QTest.qWait(10)
            assert window.tab_widget.currentIndex() == expected
            assert window.terminal is panes[expected]
            assert_keyboard_reaches(panes[expected])


def test_cmd_shift_tab_restores_pane_with_open_search(windows, activate_test_window, monkeypatch):
    from terminal_widget import TerminalWidget
    monkeypatch.setattr(TerminalWidget, 'start_process', lambda *args, **kwargs: None)
    app, (window, _) = windows
    activate_test_window(window)
    window._split_current_tab()
    pane = window.tab_terminals[0][1]
    pane.setFocus()
    window._add_new_tab()
    window._prev_tab()
    wait_for_keyboard_focus(pane)
    pane._show_search_bar()
    assert pane.isAncestorOf(app.focusWidget())
    window._next_tab()
    window._prev_tab()
    assert window.terminal is pane
    assert_keyboard_reaches(pane)


def test_cmd_shift_tab_returns_from_git_output_after_reorder(windows, activate_test_window, monkeypatch):
    from terminal_widget import TerminalWidget
    monkeypatch.setattr(TerminalWidget, 'start_process', lambda *args, **kwargs: None)
    app, (window, _) = windows
    activate_test_window(window)
    window._split_current_tab()
    chosen = window.tab_terminals[0][1]
    chosen.setFocus()
    wait_for_keyboard_focus(chosen)
    window._add_new_tab()
    window.tab_widget.tabBar().moveTab(0, 1)
    assert window.tab_widget.currentIndex() == 0
    window._show_git_output("Garden", "No changes")
    assert not window.tab_widget.isVisible()
    press_cmd_shift_arrow(app.focusWidget() or window, Qt.Key.Key_Right)
    wait_for_keyboard_focus(chosen)
    assert window.tab_widget.isVisible()
    assert window.tab_widget.currentIndex() == 1
    assert_keyboard_reaches(chosen)
    window._close_current_split()
    remaining = window.tab_terminals[1][0]
    window._next_tab()
    window._prev_tab()
    assert_keyboard_reaches(remaining)


def test_cmd_shift_window_arrows_restore_terminal_after_directory_focus(windows, activate_test_window, monkeypatch):
    from terminal_widget import TerminalWidget
    monkeypatch.setattr(TerminalWidget, 'start_process', lambda *args, **kwargs: None)
    app, (first, second) = windows
    activate_test_window(first)
    first._split_current_tab()
    pane = first.tab_terminals[0][1]
    pane.setFocus()
    wait_for_keyboard_focus(pane)
    field = first.working_dir_combo
    field.setFocus()
    wait_for_keyboard_focus(field)
    activate_test_window(second)
    second.terminal.setFocus()
    wait_for_keyboard_focus(second.terminal)
    press_cmd_shift_arrow(second.terminal, Qt.Key.Key_Up)
    assert QTest.qWaitForWindowActive(first)
    QTest.qWait(80)
    assert app.focusWidget() is pane
    assert_keyboard_reaches(pane)


def test_navigation_tab_aliases_and_opacity(windows, activate_test_window, monkeypatch):
    from dialogs import ShortcutSettingsDialog
    _, (window, other) = windows
    if sys.platform == "darwin":
        # Exercise the other platforms' bindings through Qt on Mac, too.
        assert not MainWindow._TAB_ALIASES
        monkeypatch.setattr(MainWindow, "_TAB_ALIASES", {"next_tab": "Ctrl+Tab", "prev_tab": "Ctrl+Shift+Tab"})
        opacity = {"opacity_up": "Ctrl+Shift+PgUp", "opacity_down": "Ctrl+Shift+PgDown"}
        monkeypatch.setattr(MainWindow, "_SHORTCUT_SPECS", [
            (action, opacity.get(action, seq), label, slot)
            for action, seq, label, slot in MainWindow._SHORTCUT_SPECS
        ])

    def apply(overrides):
        def change(dialog):
            dialog._reset_all()
            for action, key in overrides.items():
                dialog._on_captured(action, key)
            return dialog.DialogCode.Accepted

        with patch.object(ShortcutSettingsDialog, "exec", change), patch.object(window, "_save_config"):
            window._show_shortcut_settings()

    try:
        if sys.platform == "darwin":
            apply({})
        window._add_new_tab()
        window._add_new_tab()
        activate_test_window(window)
        window.tab_widget.setCurrentIndex(0)
        window.terminal.setFocus()
        ctrl = Qt.KeyboardModifier.ControlModifier
        both = ctrl | Qt.KeyboardModifier.ShiftModifier
        for key, mods, index in ((Qt.Key.Key_Tab, ctrl, 1), (Qt.Key.Key_Right, both, 2),
                                 (Qt.Key.Key_Backtab, both, 1), (Qt.Key.Key_Left, both, 0)):
            QTest.keyClick(window.terminal, key, mods)
            assert window.tab_widget.currentIndex() == index
            wait_for_keyboard_focus(window.terminal)
        with patch.object(window, "_save_config_debounced"), patch.object(window, "_apply_opacity_to_all_windows"):
            window._window_opacity = 80
            QTest.keyClick(window.terminal, Qt.Key.Key_PageDown, both)
            assert window._window_opacity == 75
            QTest.keyClick(window.terminal, Qt.Key.Key_PageUp, both)
            assert window._window_opacity == 80

        apply({"focus_tab_2": "Ctrl+Tab", "prev_tab": "", "new_session": "Ctrl+`"})
        for win in (window, other):
            assert win._window_menu_actions[0].shortcut().isEmpty()
            assert win.shortcut_actions["next_tab"].shortcuts() == [QKeySequence("Ctrl+Shift+Right")]
            assert not win.shortcut_actions["prev_tab"].shortcuts()
        window.tab_widget.setCurrentIndex(2)
        QTest.keyClick(window.terminal, Qt.Key.Key_Tab, ctrl)
        assert window.tab_widget.currentIndex() == 1
        apply({})
        assert window._window_menu_actions[0].shortcut() == QKeySequence("Ctrl+`")
        QTest.keyClick(window.terminal, Qt.Key.Key_Tab, ctrl)
        assert window.tab_widget.currentIndex() == 2
    finally:
        if sys.platform == "darwin":
            monkeypatch.undo()
        apply({})


@pytest.fixture
def windows():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    wins = [MainWindow(), MainWindow()]
    for w in wins:
        w.show()
    _APP.processEvents()
    yield _APP, wins
    for w in wins:
        if sip.isdeleted(w):
            continue
        w._force_closing = True
        w.close()
        w.deleteLater()
    for _ in range(3):
        _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        _APP.processEvents()


def place_cursor(point):
    QCursor.setPos(point)
    # Cocoa can deliver the synthetic Qt press before a system cursor warp
    # between displays completes, which QMenu interprets as an outside click.
    for _ in range(100):
        if QCursor.pos() == point:
            return
        QTest.qWait(5)
    assert QCursor.pos() == point


def move_pointer_to(widget):
    pos = widget.rect().center()
    place_cursor(widget.mapToGlobal(pos))
    # Deliver a window-system move even if the cursor warp already landed
    # at the requested coordinate. Qt can otherwise skip widget mouse moves.
    window = widget.window()
    QTest.mouseMove(window.windowHandle(), widget.mapTo(window, pos))


def click_window(nav, target):
    nav._force_refresh()
    item = next(nav.window_list.item(i) for i in range(nav.window_list.count())
                if nav.window_list.item(i).data(Qt.ItemDataRole.UserRole) == id(target))
    nav.window_list.scrollToItem(item)
    QTest.mouseClick(nav.window_list.viewport(), Qt.MouseButton.LeftButton,
                    pos=nav.window_list.visualItemRect(item).center())
    QApplication.processEvents()


def wait_for_keyboard_focus(widget):
    from PyQt6.QtCore import QElapsedTimer
    timer = QElapsedTimer()
    timer.start()
    while QApplication.focusWidget() is not widget and timer.elapsed() < 2000:
        QTest.qWait(10)
    assert QApplication.focusWidget() is widget


def assert_keyboard_reaches(term):
    assert QApplication.focusWidget() is term
    backend = SimpleNamespace(is_running=True)
    with patch.object(term, '_backend', backend), patch.object(term, '_write_to_backend', return_value=True) as write:
        QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_A)
    write.assert_called_once_with(b'a')


def test_navigator_press_distinguishes_target_before_release(windows):
    app, (source, target) = windows
    nav = source.nav_panel
    nav._force_refresh()
    nav.select_window(source)
    listing = nav.window_list
    item = next(listing.item(i) for i in range(listing.count())
                if listing.item(i).data(Qt.ItemDataRole.UserRole) == id(target))
    listing.scrollToItem(item)
    nav._on_item_entered(item)
    hovered = item.background()
    switched = QSignalSpy(nav.window_switch_requested)
    point = listing.visualItemRect(item).center()
    QTest.mousePress(listing.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert item.background() != hovered
    assert len(switched) == 0
    QTest.mouseRelease(listing.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert len(switched) == 1 and switched[0][0] is target


def test_click_current_window_releases_navigator_keyboard_focus(windows):
    app, (a, _) = windows
    a.activateWindow()
    app.processEvents()
    a.nav_panel.window_list.setFocus()
    click_window(a.nav_panel, a)
    assert_keyboard_reaches(a.terminal)


def test_cross_window_click_uses_active_split_not_first_terminal(windows):
    app, (a, b) = windows
    idx = b.tab_widget.currentIndex()
    first = b.terminal
    second = b._create_terminal()
    b.tab_splitters[idx].addWidget(second)
    b.tab_terminals[idx].append(second)
    b.active_terminal = second
    b.activateWindow()
    second.setFocus()
    app.processEvents()
    b.working_dir_combo.setFocus()
    a.activateWindow()
    app.processEvents()
    click_window(a.nav_panel, b)
    assert b.active_terminal is second
    assert_keyboard_reaches(second)
    assert not first.hasFocus()


@pytest.mark.parametrize("maximized", [False, True])
def test_minimized_window_is_restored_before_focus(windows, maximized, activate_test_window):
    app, (a, b) = windows
    activate_test_window(b)
    if maximized:
        b.showMaximized()
        app.processEvents()
        assert b.isMaximized()
    b.showMinimized()
    assert b.isMinimized()
    activate_test_window(a)
    a.nav_panel._switch_to_window(b)
    if app.platformName() == 'cocoa':
        # WindowActive can still report the state from before minimization.
        for _ in range(200):
            native = b._native_ns_window()
            if not b.isMinimized() and native.isVisible() and not native.isMiniaturized():
                break
            QTest.qWait(15)
        assert not native.isMiniaturized() and native.isVisible(), (
            b.windowState(), native.isMiniaturized(), native.isVisible(),
            app.applicationState(), app.activeWindow(),
        )
    assert QTest.qWaitForWindowActive(b)
    assert not b.isMinimized()
    assert b.isMaximized() is maximized
    assert_keyboard_reaches(b.terminal)


def test_maximize_all_restores_zoom_during_dock_transition(windows, activate_test_window):
    app, (first, second) = windows
    if app.platformName() != "cocoa":
        pytest.skip("Cocoa Dock transition")
    activate_test_window(first)
    for window in (first, second):
        window.showNormal()
        area = window.screen().availableGeometry()
        window.setGeometry(area.adjusted(55, 60, -100, -110))
    second.showMaximized()
    second.showMinimized()
    assert second.isMinimized() and second.isMaximized()
    states = QSignalSpy(second.windowHandle().windowStateChanged)
    first.nav_panel._maximize_all_windows()

    def snapshot(window):
        native = window._native_ns_window()
        area = window.screen().availableGeometry()
        return (window.windowState(), native.isZoomed(), native.isMiniaturized(),
                window.frameGeometry(), area)

    def filled(state):
        flags, zoomed, miniaturized, frame, area = state
        return (bool(flags & Qt.WindowState.WindowMaximized) and not flags & Qt.WindowState.WindowMinimized
                and zoomed and not miniaturized and frame == area)

    # The Dock changes the available area while it animates. Require
    # both native and Qt geometry to stay correct for a full quiet period.
    deadline = time.monotonic() + 5
    stable_since = None
    while True:
        final_states = [snapshot(window) for window in (first, second)]
        now = time.monotonic()
        if all(map(filled, final_states)):
            if stable_since is None:
                stable_since = now
            if now - stable_since >= .4:
                break
        else:
            stable_since = None
        assert now < deadline, final_states
        QTest.qWait(15)
    assert all(change[0] != Qt.WindowState.WindowNoState for change in states)


def test_floating_navigator_hands_focus_to_terminal(windows, activate_test_window):
    _, (a, b) = windows
    activate_test_window(a)
    a._open_floating_navigator(wait_for_visit=False)
    nav = MainWindow._global_window_navigator
    try:
        nav.move(a.screen().availableGeometry().center() - nav.rect().center())
        nav.show_floating()
        assert QTest.qWaitForWindowExposed(nav)
        switched = QSignalSpy(nav.window_switch_requested)
        click_window(nav, b)
        assert len(switched) == 1 and switched[0][0] is b
        wait_for_keyboard_focus(b.terminal)
        assert_keyboard_reaches(b.terminal)
    finally:
        nav.close()


def test_floating_navigator_cursor_after_switch(windows, activate_test_window):
    app, (source, target) = windows
    activate_test_window(source)
    target._ensure_quick_launch_popup()
    source._open_floating_navigator(wait_for_visit=False)
    nav = MainWindow._global_window_navigator
    original = QCursor.pos()
    try:
        nav.move(source.screen().availableGeometry().center() - nav.rect().center())
        nav.show_floating()
        assert QTest.qWaitForWindowExposed(nav)
        click_window(nav, target)
        wait_for_keyboard_focus(target.terminal)
        nav.hide()
        for panel in ('git', 'explorer'):
            if panel == 'git' and not target.git_panel_visible:
                target._toggle_git_panel(sync_visibility=False)
            if panel == 'explorer' and not target.explorer_panel_visible:
                target._toggle_explorer_panel(sync_visibility=False)
            app.processEvents()
            sidebar = target.git_panel_container if panel == 'git' else target.explorer_panel.tree_view.viewport()
            assert sidebar.isVisible()
            for widget, shape in ((target.statusBar(), Qt.CursorShape.ArrowCursor),
                                  (target.terminal, Qt.CursorShape.IBeamCursor),
                                  (sidebar, Qt.CursorShape.ArrowCursor)):
                QTest.mouseMove(widget, widget.rect().center())
                assert widget.cursor().shape() == shape
    finally:
        nav.close()
        QCursor.setPos(original)


def test_floating_native_click_transfers_focus_only_on_release(windows, activate_test_window):
    """Exercise the WM click-to-focus path, which QTest.mouseClick bypasses."""
    app, (source, target) = windows
    if app.platformName() == 'xcb':
        import shutil
        import subprocess
        if not shutil.which('xdotool'):
            pytest.skip('X11 pointer injection requires xdotool')

        def button(pressed):
            subprocess.run(['xdotool', 'mousedown' if pressed else 'mouseup', '1'], check=True)
    elif app.platformName() == 'windows':
        import ctypes

        def button(pressed):
            ctypes.windll.user32.mouse_event(0x0002 if pressed else 0x0004, 0, 0, 0, 0)
    else:
        pytest.skip('Requires an X11 or Windows desktop')

    nav = WindowNavigatorPanel()
    try:
        nav.move(app.primaryScreen().availableGeometry().center())
        nav.show_floating()
        activate_test_window(source)
        assert QTest.qWaitForWindowExposed(nav)
        nav._force_refresh()
        for destination in (source, target):
            listing = nav.window_list
            row = next(listing.item(i) for i in range(listing.count())
                       if listing.item(i).data(Qt.ItemDataRole.UserRole) == id(destination))
            listing.scrollToItem(row)
            place_cursor(listing.viewport().mapToGlobal(listing.visualItemRect(row).center()))
            button(True)
            try:
                QTest.qWait(150)
                assert app.focusWindow() is source.windowHandle()
            finally:
                button(False)
            assert QTest.qWaitForWindowActive(destination)
            # A native release is queued. An already-active window can report
            # active before Qt delivers that release and transfers focus.
            wait_for_keyboard_focus(destination.terminal)
            QTest.qWait(50)
            assert_keyboard_reaches(destination.terminal)

            place_cursor(nav.search_input.mapToGlobal(nav.search_input.rect().center()))
            button(True)
            button(False)
            assert QTest.qWaitForWindowActive(nav)
            assert nav.search_input.hasFocus()
            QTest.keyClicks(app.focusWidget(), 'sample')
            assert nav.search_input.text() == 'sample'
            nav.search_input.clear()
            activate_test_window(source)
    finally:
        nav.close()
        nav.deleteLater()


def test_native_list_press_keeps_terminal_key_until_release(windows, activate_test_window):
    app, (source, target) = windows
    if app.platformName() != 'cocoa':
        pytest.skip('AppKit key-window transitions')
    import objc
    from AppKit import NSApp, NSEvent, NSEventTypeLeftMouseDown, NSEventTypeLeftMouseUp

    nav = WindowNavigatorPanel()
    try:
        nav.show_floating()
        activate_test_window(source)
        nav._force_refresh()
        listing = nav.window_list
        row = next(listing.item(i) for i in range(listing.count())
                   if listing.item(i).data(Qt.ItemDataRole.UserRole) == id(target))
        listing.scrollToItem(row)
        view = objc.objc_object(c_void_p=int(nav.winId()))
        source_window = objc.objc_object(c_void_p=int(source.winId())).window()
        target_window = objc.objc_object(c_void_p=int(target.winId())).window()
        pos = listing.viewport().mapTo(nav, listing.visualItemRect(row).center())
        point = view.convertPoint_toView_((pos.x(), pos.y()), None)
        for before in (source_window, target_window):
            for kind in (NSEventTypeLeftMouseDown, NSEventTypeLeftMouseUp):
                event = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                    kind, point, 0, 1, view.window().windowNumber(), None, 1, 1, 1.0)
                NSApp.sendEvent_(event)
                app.processEvents()
                assert NSApp.keyWindow() == (before if kind == NSEventTypeLeftMouseDown else target_window)
            assert_keyboard_reaches(target.terminal)
    finally:
        nav.close()
        nav.deleteLater()


@pytest.mark.parametrize('edge', ['top', 'bottom', 'left', 'right'])
def test_stowed_floating_navigator_shows_live_markers(windows, edge, activate_test_window):
    _, (host, target) = windows
    panel = WindowNavigatorPanel()
    try:
        panel.show()
        activate_test_window(host)
        panel.select_window(host)
        tab = panel._edge_tab
        tab.stow(panel.screen(), edge, panel.frameGeometry())
        assert tab.isVisible() and not panel.isVisible()
        if QApplication.platformName() == 'cocoa':
            import objc
            # Dock preview tools enumerate these top-level accessibility elements.
            assert not objc.objc_object(c_void_p=int(tab.winId())).window().isAccessibilityElement()
            assert objc.objc_object(c_void_p=int(panel.winId())).window().isAccessibilityElement()

        marker = tab._marker_center()
        center = QPointF(tab.width() / 2, tab.height() / 2)
        offset = QPointF(0, 20) if edge in ('left', 'right') else QPointF(-20, 0)
        assert marker == center + offset

        def dot_colors():
            tab._fade.setCurrentTime(tab._fade.duration())
            image = tab.grab().toImage()
            scale = image.devicePixelRatio()
            return tuple(image.pixelColor((point * scale).toPoint()).name()
                         for point in (marker, center - offset))

        idle = dot_colors()
        host._set_nav_output(host.terminal, True)
        assert dot_colors() == idle
        target._set_nav_output(target.terminal, True)
        assert tab._pulse_timer.isActive()
        assert dot_colors()[0] != idle[0]
        with patch('main_window.play_notify_sound'):
            host._request_nav_attention(host.terminal)
        assert not tab._pulse_timer.isActive()
        assert dot_colors() == ('#2ecc71', idle[1])
        host._clear_nav_attention()
        assert tab._pulse_timer.isActive()
        output, unused = dot_colors()
        assert output not in (idle[0], '#2ecc71') and unused == idle[1]
        target._set_nav_output(target.terminal, False)
        assert dot_colors() == idle
        assert not tab._pulse_timer.isActive()
        target._set_nav_output(target.terminal, True)
        tab.reveal()
        assert not tab.isVisible() and not tab._pulse_timer.isActive()
    finally:
        panel.close()
        panel.deleteLater()


def test_fold_state_shared_by_existing_and_new_windows(windows):
    app, wins = windows
    first, second = wins
    MainWindow._set_navigator_dock_mode('embed')
    for window in wins:
        if not window.explorer_panel_visible:
            window._toggle_explorer_panel()
    MainWindow._set_embed_enabled_all(True)
    first.nav_panel.fold_button.setChecked(False)
    first.nav_panel.fold_button.click()
    third = MainWindow()
    wins.append(third)
    third.show()
    app.processEvents()
    for window in wins:
        assert window.nav_panel.fold_button.isChecked()
        assert window.nav_panel.navigator_body.isHidden()
        assert window.nav_resize_handle.isHidden()
    second._toggle_window_navigator()
    for window in wins:
        assert not window.nav_panel.fold_button.isChecked()
        assert not window.nav_panel.navigator_body.isHidden()
    assert first.nav_resize_handle.isVisible()
    assert second.nav_resize_handle.isVisible()


def test_switch_button_bottom_stripe_tracks_its_own_window(windows):
    from PyQt6.QtGui import QPalette

    app, (host, peer) = windows
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    for window, color in ((host, '#ff9900'), (peer, '#80daff')):
        if not window.explorer_panel_visible:
            window._toggle_explorer_panel()
        window.nav_panel.set_folded(True)
        window._set_window_color(color)

    def check(window):
        button = window.nav_panel.window_menu_button
        assert button.isVisible()
        image = button.grab().toImage()
        title_color = window.title_label.palette().color(QPalette.ColorRole.WindowText)
        y = image.height() - round(2 * image.devicePixelRatio())
        for x in (image.width() // 4, image.width() // 2, 3 * image.width() // 4):
            assert image.pixelColor(x, y) == title_color
        return title_color.name()

    for theme in ('石墨灰', '浅色'):
        host._apply_theme_to_all_windows(theme)
        for window in (host, peer):
            window._flush_window_appearance()
        app.processEvents()
        assert check(host) != check(peer)

    host._apply_restored_window_state({'color': '#4eb959'}, apply_geometry=False)
    peer.activateWindow()
    app.processEvents()
    assert check(host) == host._themed_window_color()
    peer.nav_panel.window_menu_button.click()
    try:
        assert peer.nav_panel._folded_menu.isVisible()
        assert check(peer) == peer._themed_window_color()
    finally:
        peer.nav_panel._folded_menu.close()


@pytest.mark.parametrize('theme', ['午夜黑', '暗夜紫', '浅色'])
def test_folded_header_switches_windows_without_expanding(windows, theme):
    app, (host, target) = windows
    MainWindow._set_navigator_dock_mode('embed')
    if not host.explorer_panel_visible:
        host._toggle_explorer_panel()
    MainWindow._set_embed_enabled_all(True)
    host._apply_theme(theme)
    host.activateWindow()
    QApplication.setActiveWindow(host)
    QTest.qWait(350)
    nav = host.nav_panel
    with patch('app_config.update_config'):
        nav.fold_button.setChecked(False)
        QTest.mouseClick(nav.fold_button, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert nav.window_menu_button.isVisible()
    nav._force_refresh()
    listing = nav.window_list
    target_row = next(i for i in range(listing.count()) if nav._resolve_window(listing.item(i)) is target)

    host_row = next(i for i in range(listing.count()) if nav._resolve_window(listing.item(i)) is host)
    hover_samples = []

    nav.window_menu_button.click()
    menu = nav._folded_menu
    QTest.qWait(60)
    action = menu.actions()[target_row]
    assert [a.data() for a in menu.actions() if a.data() and a.isChecked()] == [id(host)]
    host_item = listing.item(host_row)
    current_bg = host_item.background().color().name()
    def check_bounds(action):
        rect = menu.actionGeometry(action)
        rect.setWidth(14)
        image = menu.grab(rect).toImage()
        mid = image.height() // 2
        radius = round(6 * image.devicePixelRatio())
        pixels = [(x, y) for y in range(mid - radius, mid + radius)
                  for x in range(image.width())
                  if image.pixelColor(x, y) != image.pixelColor(image.width() - 1, y)]
        assert pixels
        xs, ys = zip(*pixels)
        return rect.x() * image.devicePixelRatio() + min(xs), max(xs) - min(xs), max(ys) - min(ys)

    menu.hover_action.setChecked(True)
    window_check = check_bounds(menu.actions()[host_row])
    footer_check = check_bounds(menu.hover_action)
    assert all(abs(a - b) <= 1 for a, b in zip(window_check, footer_check))
    assert max(window_check[1:]) <= 10 * menu.devicePixelRatioF()
    for row, previous in ((host_row, target_row), (target_row, host_row)):
        hovered = menu.actions()[row]
        point = menu.actionGeometry(hovered).center()
        # Move across the row as a pointer would, including Qt's
        # initial movement threshold when a menu has just opened.
        for dx in range(-12, 1, 2):
            QTest.mouseMove(menu.windowHandle(), point + QPoint(dx, 0))
        app.processEvents()
        pixmap = menu.grab()
        image = pixmap.toImage()
        colors = []
        for index in (row, previous):
            rect = menu.actionGeometry(menu.actions()[index])
            # Sample the row background inside the trailing padding.
            colors.append(image.pixelColor(round((rect.right() - 6) * pixmap.devicePixelRatio()),
                                           round(rect.center().y() * pixmap.devicePixelRatio())).name())
        hover_samples.append((menu.activeAction() is hovered, *colors))
    QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())
    menu.close()
    app.processEvents()
    assert len(hover_samples) == 2
    over_host, over_target = hover_samples
    assert over_host[0] and over_host[1] == current_bg and over_host[2] != current_bg
    assert over_target == (True, nav._theme['bg_hover'].lower(), current_bg)
    assert not nav.navigator_body.isVisible()
    assert_keyboard_reaches(target.terminal)
    target.nav_panel._show_folded_windows()
    target_menu = target.nav_panel._folded_menu
    assert [a.data() for a in target_menu.actions() if a.data() and a.isChecked()] == [id(target)]
    target_menu.close()


@pytest.mark.parametrize('drop', ['down', 'up', 'outside', 'reenter', 'escape', 'enter_key', 'footer', 'same', 'left_screen'])
def test_switcher_drag_reorders_or_cancels(windows, drop, tmp_path, monkeypatch):
    import app_config

    app, (host, peer) = windows
    monkeypatch.setenv('STELLAR_DATA_DIR', str(tmp_path))
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    if not host.explorer_panel_visible:
        host._toggle_explorer_panel()
    host.raise_()
    host.activateWindow()
    QApplication.setActiveWindow(host)
    QTest.qWait(350)
    nav = host.nav_panel
    nav.set_folded(True)
    nav._set_sort_mode('time')
    original_cursor = QCursor.pos()
    button = nav.window_menu_button
    place_cursor(button.mapToGlobal(button.rect().center()))
    nav._show_folded_windows(from_hover=True)
    menu = nav._folded_menu
    actions = [a for a in menu.actions() if a.data() is not None]
    original = [a.data() for a in actions]
    assert len(original) == 2
    src, dst = (1, 0) if drop == 'up' else (0, 1)
    if drop == 'left_screen':
        src = original.index(id(peer))
        dst = 1 - src
    start = menu.actionGeometry(actions[src]).center()
    rect = menu.actionGeometry(actions[dst])
    end = QPoint(rect.center().x(), rect.top() + 2 if drop == 'up' else rect.bottom() - 2)
    if drop == 'same':
        end = start + QPoint(QApplication.startDragDistance() + 2, 0)
    elif drop == 'footer':
        end = menu.actionGeometry(menu.hover_action).center()

    try:
        place_cursor(menu.mapToGlobal(start))
        with patch.object(nav, '_switch_to_window') as switch:
            QTest.mousePress(menu, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(menu, end)
            if drop in ('up', 'down'):
                with patch.object(menu, 'update', wraps=menu.update) as repaint:
                    for dx in (2, 4, 6):
                        QTest.mouseMove(menu, end + QPoint(dx, 0))
                    repaint.assert_not_called()
                    opposite_y = rect.bottom() - 2 if drop == 'up' else rect.top() + 2
                    QTest.mouseMove(menu, QPoint(end.x(), opposite_y))
                    repaint.assert_called_once()
                    region, = repaint.call_args.args
                    assert region.contains(QPoint(end.x(), rect.top()))
                    assert region.contains(QPoint(end.x(), rect.bottom()))
                    assert not region.contains(rect.center())
                    # Either side of the boundary between rows is the same drop.
                    adjacent_y = rect.bottom() + 2 if drop == 'up' else rect.top() - 2
                    QTest.mouseMove(menu, QPoint(end.x(), adjacent_y))
                    repaint.assert_called_once()
                QTest.mouseMove(menu, end)
                y = rect.top() if drop == 'up' else rect.bottom() + 1
                pixmap = menu.grab()
                scale = pixmap.devicePixelRatio()
                assert pixmap.toImage().pixelColor(int(end.x() * scale), int(y * scale)) == nav.window_list.indicator_color
            if drop == 'enter_key':
                QTest.keyClick(menu, Qt.Key.Key_Return)
                assert nav._folded_menu is menu
            if drop == 'escape':
                QTest.keyClick(menu, Qt.Key.Key_Escape)
                assert nav._folded_menu is None
                QTest.mouseRelease(host.terminal, Qt.MouseButton.LeftButton)
            else:
                if drop == 'left_screen':
                    with monkeypatch.context() as screen:
                        screen.setattr(peer, '_screen_key', lambda: 'other-screen')
                        nav._force_refresh()
                        assert original[src] not in [a.data() for a in menu.actions()]
                        assert menu._drag_pos is None
                    nav._force_refresh()
                    assert original[src] in [a.data() for a in menu.actions()]
                if drop in ('outside', 'reenter'):
                    outside = QPoint(menu.width() + 20, end.y())
                    place_cursor(menu.mapToGlobal(outside))
                    QTest.mouseMove(menu, outside)
                    QTest.qWait(45)
                    assert menu.isVisible()
                    if drop == 'outside':
                        end = outside
                    else:
                        place_cursor(menu.mapToGlobal(end))
                        QTest.mouseMove(menu, end)
                QTest.mouseRelease(menu, Qt.MouseButton.LeftButton, pos=end)
            app.processEvents()
            switch.assert_not_called()
        if drop in ('up', 'down', 'reenter', 'enter_key'):
            assert [a.data() for a in menu.actions() if a.data() is not None] == original[::-1]
            assert nav._sort_mode == peer.nav_panel._sort_mode == 'manual'
            config = app_config.read_config()
            expected = [nav._window_refs[wid]()._workspace_id for wid in original[::-1]]
            assert config['navigator_manual_order'][:len(expected)] == expected
            assert nav._manual_order == peer.nav_panel._manual_order
        else:
            assert nav._sort_mode == 'time'
            assert nav._switch_on_hover
            if drop in ('outside', 'left_screen'):
                assert nav._folded_menu is None
    finally:
        if nav._folded_menu is not None:
            nav._folded_menu.close()
        QCursor.setPos(original_cursor)


@pytest.mark.parametrize('theme', ['午夜黑', '暗夜紫', '浅色'])
def test_switcher_hover_preference_and_manual_click(windows, tmp_path, monkeypatch, theme):
    import app_config
    from i18n import t
    from PyQt6.QtGui import QHelpEvent
    from PyQt6.QtWidgets import QToolTip

    app, (host, peer) = windows
    monkeypatch.setenv('STELLAR_DATA_DIR', str(tmp_path))
    if QApplication.platformName() == 'offscreen':
        monkeypatch.setattr(QApplication, 'applicationState', lambda: Qt.ApplicationState.ApplicationActive)
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    if not host.explorer_panel_visible:
        host._toggle_explorer_panel()
    host._apply_theme(theme)
    host.raise_()
    host.activateWindow()
    QApplication.setActiveWindow(host)
    if QApplication.platformName() == 'cocoa':
        from AppKit import NSApplication
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    QTest.qWait(350)
    nav = host.nav_panel
    nav.set_folded(True)
    button = nav.window_menu_button
    original = QCursor.pos()

    def move(widget):
        menu = nav._folded_menu
        if widget is host.terminal and menu is not None:
            # The popup can cover the terminal's center on a small screen.
            # Leave through a visible corner outside the menu and its anchor.
            area = host.screen().availableGeometry().intersected(
                host.rect().translated(host.mapToGlobal(QPoint()))).adjusted(4, 4, -4, -4)
            anchor = button.rect().translated(button.mapToGlobal(QPoint()))
            point = next(p for p in (area.bottomRight(), area.bottomLeft(), area.topRight(), area.topLeft())
                         if not menu.contains_menu_point(p) and not anchor.contains(p))
            place_cursor(point)
            QTest.mouseMove(host.windowHandle(), host.mapFromGlobal(point))
        else:
            move_pointer_to(widget)
        app.processEvents()

    def button_fill():
        image = button.grab().toImage()
        x = image.width() // 2
        inset = round(3 * image.devicePixelRatio())
        return (image.pixelColor(x, inset), image.pixelColor(x, image.height() - 1 - inset))

    try:
        move(host.terminal)
        idle = button_fill()
        assert idle[0] == idle[1]
        move(button)
        QTest.qWait(40)
        assert nav._folded_menu is not None
        hover = button_fill()
        assert hover[0] != hover[1]
        move(nav._folded_menu)
        assert button_fill() == hover
        move(host.terminal)
        for _ in range(50):
            if nav._folded_menu is None:
                break
            QTest.qWait(20)
        assert nav._folded_menu is None
        assert button_fill() == idle
        move(button)
        QTest.qWait(40)
        assert nav._folded_menu is not None
        menu = nav._folded_menu
        assert menu is not None and menu.isVisible()
        point = button.rect().center()
        QApplication.sendEvent(button, QHelpEvent(QEvent.Type.ToolTip, point, button.mapToGlobal(point)))
        assert not QToolTip.isVisible()
        option = menu.hover_action
        assert option.text() == t('window.switch_on_hover')
        assert option.isCheckable() and option.isChecked()
        rect = menu.actionGeometry(option)
        assert rect.height() < menu.actionGeometry(menu.actions()[0]).height()
        # Compare the configured sizes in their original units. A headless
        # Windows font engine may report -1 for the resolved pixel size.
        if menu.font().pixelSize() > 0:
            assert 0 < option.font().pixelSize() < menu.font().pixelSize()
        else:
            assert 0 < option.font().pointSizeF() < menu.font().pointSizeF()
        checked = menu.grab(rect).toImage()
        option.setChecked(False)
        unchecked = menu.grab(rect).toImage()
        option.setChecked(True)
        assert checked != unchecked
        # Compare the rendered label against explicit reference colors. Text can
        # occupy just the left edge of a wide menu, and font rasterization varies.
        style = menu.styleSheet()
        menu.setActiveAction(None)
        def render_footer(color):
            menu.setStyleSheet(style + f"QMenu::item:non-exclusive {{ color: {color}; }}")
            return menu.grab(menu.actionGeometry(option)).toImage()
        normal = menu.grab(menu.actionGeometry(option)).toImage()
        assert render_footer(nav._theme['text_dim']) == normal
        assert render_footer('transparent') != normal
        menu.setStyleSheet(style)
        place_cursor(menu.mapToGlobal(menu.actionGeometry(option).center()))
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(option).center())
        assert nav._folded_menu is None
        assert app_config.read_config()['navigator_switch_on_hover'] is False
        assert not peer.nav_panel._switch_on_hover
        rebuilt = WindowNavigatorPanel(embedded=True)
        try:
            assert not rebuilt._switch_on_hover
        finally:
            rebuilt.deleteLater()
        move(host.terminal)
        move(button)
        QTest.qWait(220)
        assert nav._folded_menu is None
        assert button_fill() == hover
        move(host.terminal)
        assert button_fill() == idle
        move(button)
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        menu = nav._folded_menu
        assert menu.isVisible() and not menu.hover_action.isChecked()
        place_cursor(menu.mapToGlobal(menu.actionGeometry(menu.hover_action).center()))
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(menu.hover_action).center())
        assert peer.nav_panel._switch_on_hover
        move(host.terminal)
        move(button)
        QTest.qWait(220)
        menu = nav._folded_menu
        assert menu is not None
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        QTest.qWait(220)
        assert nav._folded_menu is None
        move(host.terminal)
        QTest.qWait(30)
        move(button)
        QTest.qWait(220)
        assert nav._folded_menu is not None
    finally:
        if nav._folded_menu:
            nav._folded_menu.close()
        QCursor.setPos(original)


@pytest.mark.parametrize('toolbar', [False, True])
def test_switcher_handoff_under_stationary_pointer(windows, monkeypatch, tmp_path, toolbar):
    app, (host, target) = windows
    monkeypatch.setenv('STELLAR_DATA_DIR', str(tmp_path))
    if QApplication.platformName() == 'offscreen':
        monkeypatch.setattr(QApplication, 'applicationState', lambda: Qt.ApplicationState.ApplicationActive)
    elif QApplication.platformName() == 'cocoa':
        from AppKit import NSApplication
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    for window in (host, target):
        if not window.explorer_panel_visible:
            window._toggle_explorer_panel()
    QTest.qWait(350)
    for window in (host, target):
        window.setGeometry(70, 80, 960, 540)
        window.nav_panel.set_folded(True)
        window.nav_panel._force_refresh()
    host._set_toolbar_window_switcher(toolbar)
    host.raise_()
    host.activateWindow()
    QApplication.setActiveWindow(host)
    host.terminal.setFocus()
    QTest.qWait(100)
    original = QCursor.pos()
    try:
        for widget in (host.terminal, host.nav_panel.window_menu_button):
            move_pointer_to(widget)
            QTest.qWait(40)
        menu = host.nav_panel._folded_menu
        assert menu is not None
        # The popup has the mouse grab even though the pointer is on its button.
        anchor = menu.mapFromGlobal(QCursor.pos())
        assert not menu.rect().contains(anchor)
        for _ in range(2):
            QTest.mouseClick(menu.windowHandle(), Qt.MouseButton.LeftButton, pos=anchor)
            QTest.qWait(40)
            assert host.nav_panel._folded_menu is menu and menu.isVisible()
        QTest.mouseDClick(menu.windowHandle(), Qt.MouseButton.LeftButton, pos=anchor)
        QTest.qWait(40)
        assert host.nav_panel._folded_menu is menu and menu.isVisible()
        menu.setActiveAction(next(a for a in menu.actions() if a.data() == id(target)))
        QTest.keyClick(menu, Qt.Key.Key_Return)
        QTest.qWait(100)
        assert app.activeWindow() is target
        assert target.nav_panel._folded_menu is None
        assert_keyboard_reaches(target.active_terminal)
    finally:
        QCursor.setPos(original)


def test_dismissed_hover_menu_waits_for_a_window_change(windows, activate_test_window):
    app, (host, peer) = windows
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    host._set_toolbar_window_switcher(True)
    host.nav_panel.fold_button.setChecked(True)
    activate_test_window(host)
    original = QCursor.pos()
    button = host.nav_panel.window_menu_button
    try:
        move_pointer_to(host.terminal)
        # A delayed enter can reach the button of the window behind the host.
        background = peer.nav_panel.window_menu_button
        with patch.object(QCursor, 'pos', return_value=background.mapToGlobal(background.rect().center())):
            background._open_on_hover()
        assert peer.nav_panel._folded_menu is None
        move_pointer_to(button)
        QTest.qWait(100)
        menu = host.nav_panel._folded_menu
        assert menu is not None and menu.isVisible()
        focus_changes = []
        app.focusWindowChanged.connect(focus_changes.append)
        try:
            menu.hide()  # Cocoa dismisses the popup before reporting a new key window.
            QTest.qWait(500)
        finally:
            app.focusWindowChanged.disconnect(focus_changes.append)
        assert peer.windowHandle() not in focus_changes
        assert host.nav_panel._folded_menu is None
        assert app.activeWindow() is not peer
        assert peer.nav_panel._folded_menu is None
    finally:
        move_pointer_to(host.terminal)
        QTest.qWait(50)
        QCursor.setPos(original)


@pytest.mark.parametrize('offset, hover_area, toolbar', [
    (0, 'button', False), (80, 'button', False), (80, 'row', False), (80, 'font', False),
    (80, 'font', True),
])
def test_hover_switcher_follows_repeated_window_cycles(windows, monkeypatch, tmp_path, offset, hover_area, toolbar):
    app, wins = windows
    wins.append(MainWindow())
    wins[-1].show()
    if app.platformName() == 'cocoa':
        from AppKit import (NSApplication, NSEvent, NSEventModifierFlagCommand,
                            NSEventModifierFlagShift, NSEventTypeKeyDown)
        native_app = NSApplication.sharedApplication()
        native_app.activateIgnoringOtherApps_(True)
    else:
        monkeypatch.setattr(QApplication, 'applicationState', lambda: Qt.ApplicationState.ApplicationActive)
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    for i, w in enumerate(wins):
        if not w.explorer_panel_visible:
            w._toggle_explorer_panel()
        w.setGeometry(70 + offset * i, 80 + offset * i, 960, 540)
        w.nav_panel.set_folded(True)
        w.nav_panel._force_refresh()
    host = wins[0]
    if toolbar:
        monkeypatch.setenv('STELLAR_DATA_DIR', str(tmp_path))
        host._set_toolbar_window_switcher(True)
        assert all(w.nav_panel.in_title_slot for w in wins)
    host.raise_()
    host.activateWindow()
    QApplication.setActiveWindow(host)
    QTest.qWait(350)
    original = QCursor.pos()
    try:
        button = host.nav_panel.window_menu_button
        for widget in (host.terminal, button):
            move_pointer_to(widget)
            QTest.qWait(50)
        menu = host.nav_panel._folded_menu
        assert menu is not None
        if hover_area == 'row':
            row = menu.actionGeometry(menu.actions()[0]).center()
            place_cursor(menu.mapToGlobal(row))
            QTest.mouseMove(menu, row)
        elif hover_area == 'font':
            menu.setActiveAction(menu.font_menu.menuAction())
            QTest.keyClick(menu, Qt.Key.Key_Right)
            sizes = menu.font_menu
            point = sizes.actionGeometry(sizes.actions()[2]).center()
            place_cursor(sizes.mapToGlobal(point))
            QTest.mouseMove(sizes, point)
            assert not menu.frameGeometry().contains(QCursor.pos())
        stationary = QCursor.pos()
        anchor = menu.pos()
        index = 0
        for direction in (-1, -1, -1, 1, 1, 1) * 2:
            if app.platformName() == 'cocoa':
                flags = NSEventModifierFlagCommand
                if direction == 1:
                    flags |= NSEventModifierFlagShift
                event = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
                    NSEventTypeKeyDown, (0, 0), flags, 0, wins[index]._native_ns_window().windowNumber(),
                    None, "`", "`", False, 50)
                native_app.postEvent_atStart_(event, False)
            else:
                MainWindow._cycle_windows(direction)
            index = (index + direction) % len(wins)
            QTest.qWait(100)
            menu = wins[index].nav_panel._folded_menu
            assert QCursor.pos() == stationary
            assert menu is not None and menu.isVisible()
            assert menu.pos() == anchor
            assert QApplication.activePopupWidget() is (menu.font_menu if hover_area == 'font' else menu)
            assert menu._window_actions.checkedAction().data() == id(wins[index])
        # macOS can consume Cmd+` before the application's keyDown monitor.
        # Transfer key-window ownership independently of _cycle_windows, across
        # a full wrap, including a handoff with the old popup already hidden.
        for target in (wins[2], wins[1], host):
            if target is wins[1]:
                menu.hide()
            if app.platformName() == 'cocoa':
                target._native_ns_window().makeKeyAndOrderFront_(None)
            else:
                # The offscreen plugin has no window manager to grant focus.
                app.setActiveWindow(target)
            QTest.qWait(150)
            menu = target.nav_panel._folded_menu
            assert QCursor.pos() == stationary
            assert menu is not None and menu.isVisible() and menu.pos() == anchor
            assert QApplication.activePopupWidget() is (menu.font_menu if hover_area == 'font' else menu)
            assert menu._window_actions.checkedAction().data() == id(target)
        QTest.qWait(1200)
        assert QCursor.pos() == stationary
        assert host.nav_panel._folded_menu is menu and menu.isVisible()
        assert all(w.nav_panel._folded_menu is None for w in wins if w is not host)
        # Large fonts can make the menu overlap the terminal's center.
        outside = host.terminal.mapToGlobal(host.terminal.rect().bottomRight() - QPoint(4, 4))
        assert not menu.contains_menu_point(outside)
        if hover_area == 'font':
            QTest.keyClick(menu.font_menu, Qt.Key.Key_Escape)
            QTest.qWait(100)
            assert QApplication.activePopupWidget() is None
        place_cursor(outside)
        for _ in range(50):
            if QApplication.activePopupWidget() is None:
                break
            QTest.qWait(10)
        assert QApplication.activePopupWidget() is None
    finally:
        for w in wins:
            if w.nav_panel._folded_menu is not None:
                w.nav_panel._folded_menu.close()
        QCursor.setPos(original)


@pytest.mark.parametrize('from_hover', [False, True])
@pytest.mark.parametrize('sidebar_open', [False, True])
def test_switcher_can_expand_window_list_without_shortcut(windows, from_hover, sidebar_open, activate_test_window):
    from i18n import t

    app, (host, peer) = windows
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    host._set_toolbar_window_switcher(True)
    if host.explorer_panel_visible != sidebar_open:
        host._toggle_explorer_panel()
    assert host._file_sidebar_open() == sidebar_open
    nav = host.nav_panel
    nav.fold_button.setChecked(True)
    app.processEvents()
    assert nav.in_title_slot
    place_cursor(host.terminal.mapToGlobal(host.terminal.rect().center()))
    activate_test_window(host)
    QTest.qWait(100)
    host.shortcut_actions['toggle_navigator'].setShortcut(QKeySequence())
    if from_hover:
        place_cursor(nav.window_menu_button.mapToGlobal(nav.window_menu_button.rect().center()))
    nav._show_folded_windows(from_hover=from_hover)
    menu = nav._folded_menu
    assert menu.list_action.text() == t('window.show_window_list')
    point = menu.actionGeometry(menu.list_action).center()
    if QApplication.platformName() == 'cocoa':
        place_cursor(menu.mapToGlobal(point))
        QTest.mouseMove(menu, point)
    QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=point)
    app.processEvents()
    assert nav._folded_menu is None
    assert nav.navigator_body.isVisible()
    assert not peer.nav_panel.fold_button.isChecked()
    assert peer.nav_panel.navigator_body.isVisible() == peer._file_sidebar_open()
    assert nav.fold_button.isVisible()
    nav.fold_button.click()
    app.processEvents()
    assert not nav.navigator_body.isVisible()
    assert nav.window_menu_button.isVisible()
    assert peer.nav_panel.window_menu_button.isVisible()


def test_switcher_preference_write_failure_preserves_all_windows(windows, tmp_path, monkeypatch):
    import app_config
    from message_box import MessageBox as QMessageBox

    app, (host, peer) = windows
    monkeypatch.setenv('STELLAR_DATA_DIR', str(tmp_path))
    nav = host.nav_panel
    # A failed write should leave both the configuration and the open menus in sync.
    assert app_config.update_config({'navigator_switch_on_hover': True, 'unrelated': 42})
    config = app_config.get_config_path()
    previous = config.read_bytes()
    nav._show_folded_windows()
    menu = nav._folded_menu
    with patch.object(app_config, 'atomic_write_json', return_value=False), \
            patch.object(QMessageBox, 'warning') as warning:
        menu.hover_action.trigger()
        warning.assert_called_once()
    assert config.read_bytes() == previous
    assert nav._switch_on_hover and peer.nav_panel._switch_on_hover
    assert menu.hover_action.isChecked()
    menu.hover_action.trigger()
    assert not nav._switch_on_hover and not peer.nav_panel._switch_on_hover
    assert app_config.read_config()['navigator_switch_on_hover'] is False
    assert app_config.read_config()['unrelated'] == 42
    menu.close()


def test_switcher_window_font_changes_live_and_persists(windows, tmp_path, monkeypatch):
    import app_config
    from message_box import MessageBox as QMessageBox

    app, (host, peer) = windows
    monkeypatch.setenv('STELLAR_DATA_DIR', str(tmp_path))
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    if not host.explorer_panel_visible:
        host._toggle_explorer_panel()
    host.raise_()
    host.activateWindow()
    QApplication.setActiveWindow(host)
    QTest.qWait(350)
    nav = host.nav_panel
    nav.set_folded(True)
    nav._force_refresh()
    original_cursor = QCursor.pos()
    try:
        button = nav.window_menu_button
        place_cursor(button.mapToGlobal(button.rect().center()))
        nav._show_folded_windows(from_hover=True)
        menu = nav._folded_menu
        sizes = menu.font_menu
        choices = {a.data(): a for a in sizes.actions()}
        row = menu.actions()[0]
        base_height = menu.actionGeometry(row).height()
        footer_height = menu.actionGeometry(menu.hover_action).height()
        list_font = nav.window_list.font()
        assert choices[0].isChecked()
        menu.setActiveAction(sizes.menuAction())
        QTest.keyClick(menu, Qt.Key.Key_Right)
        assert sizes.isVisible()
        point = sizes.actionGeometry(choices[24]).center()
        place_cursor(sizes.mapToGlobal(point))
        QTest.mouseMove(sizes, point)
        QTest.qWait(60)
        assert nav._folded_menu is menu and sizes.isVisible()
        QTest.mouseClick(sizes, Qt.MouseButton.LeftButton, pos=point)
        app.processEvents()
        assert menu.isVisible() and choices[24].isChecked()
        assert row.font().pointSize() == peer.nav_panel._switch_font_size == 24
        assert menu.actionGeometry(row).height() > base_height
        assert menu.actionGeometry(menu.hover_action).height() == footer_height
        assert nav.window_list.font() == list_font
        assert app_config.read_config()['navigator_switch_font_size'] == 24
        fresh = WindowNavigatorPanel(embedded=True)
        try:
            assert fresh._switch_font_size == 24
        finally:
            fresh.deleteLater()
        with patch.object(app_config, 'update_config', return_value=False), patch.object(QMessageBox, 'warning'):
            choices[10].trigger()
        assert choices[24].isChecked() and peer.nav_panel._switch_font_size == 24
        sizes.setActiveAction(choices[0])
        QTest.keyClick(sizes, Qt.Key.Key_Return)
        assert choices[0].isChecked() and menu.actionGeometry(row).height() == base_height
        assert peer.nav_panel._switch_font_size == app_config.read_config()['navigator_switch_font_size'] == 0
    finally:
        if nav._folded_menu is not None:
            nav._folded_menu.close()
        QCursor.setPos(original_cursor)


def test_open_switcher_tracks_screen_changes_and_window_closure(windows, monkeypatch):
    app, (host, peer) = windows
    nav = host.nav_panel
    peer_screen = ['other']
    monkeypatch.setattr(host, '_screen_key', lambda: 'home')
    monkeypatch.setattr(peer, '_screen_key', lambda: peer_screen[0])
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    if not host.explorer_panel_visible:
        host._toggle_explorer_panel()
    nav.set_folded(True)
    nav._force_refresh()
    button = nav.window_menu_button
    extra = MainWindow()
    monkeypatch.setattr(extra, '_screen_key', lambda: 'home')
    extra.show()
    host.raise_()
    host.activateWindow()
    QApplication.setActiveWindow(host)
    QTest.qWait(350)
    nav.set_folded(True)
    nav._force_refresh()

    def inspect(menu):
        app.processEvents()
        def listed():
            assert menu.actions()[-4].isSeparator()
            assert menu.actions()[-3:] == [menu.font_menu.menuAction(), menu.hover_action, menu.list_action]
            return [a.data() for a in menu.actions() if a.data() is not None]
        try:
            assert id(extra) in listed() and id(peer) not in listed()
            with patch('main_window.play_notify_sound'):
                peer._request_nav_attention(peer.terminal)
            assert button._marker is None
            active = next(a for a in menu.actions() if a.data() == id(host))
            menu.setActiveAction(active)
            peer_screen[0] = 'home'
            MainWindow._broadcast_navigator_refresh()
            app.processEvents()
            assert button._marker == (True, None)
            assert id(peer) in listed()
            assert all(menu.rect().contains(menu.actionGeometry(a)) for a in menu.actions())
            assert menu.activeAction() is active
            nav._compact_mode = False
            peer.setWindowTitle('A & B')
            nav._set_sort_mode('name')
            app.processEvents()
            assert listed() == [nav.window_list.item(i).data(Qt.ItemDataRole.UserRole)
                                for i in range(nav.window_list.count())]
            peer_action = next(a for a in menu.actions() if a.data() == id(peer))
            assert 'A && B' in peer_action.text()
            assert menu.activeAction() is active
            peer_screen[0] = 'other'
            MainWindow._broadcast_navigator_refresh()
            extra._force_closing = True
            extra.close()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()
            assert listed() == [id(host)]
            assert button._marker is None
            assert not button._pulse_timer.isActive()
        finally:
            menu.close()
    try:
        nav._show_folded_windows()
        inspect(nav._folded_menu)
    finally:
        if not sip.isdeleted(extra):
            extra._force_closing = True
            extra.close()
            extra.deleteLater()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('theme', ['午夜黑', '浅色'])
def test_folded_menu_uses_live_window_colors_and_markers(windows, theme, activate_test_window):
    app, (host, target) = windows
    host._apply_theme(theme)
    activate_test_window(host)
    nav = host.nav_panel
    nav._force_refresh()
    nav.select_window(host)

    def inspect_menu(menu):
        app.processEvents()
        actions = {a.data(): a for a in menu.actions()}
        rect = menu.actionGeometry(actions[id(target)])
        def rendered_row():
            return menu.grab(rect).toImage()
        def marker():
            image = rendered_row()
            scale = image.devicePixelRatio()
            return image.pixelColor(int((rect.width() - 15) * scale),
                                    int((rect.center().y() - rect.top()) * scale))
        try:
            image = rendered_row()
            listing = nav.window_list
            target_color = next(listing.item(i).foreground().color() for i in range(listing.count())
                                if nav._resolve_window(listing.item(i)) is target)
            assert any(image.pixelColor(x, y) == target_color
                       for x in range(image.width() // 2) for y in range(image.height()))
            host.terminal._process_output_text("local output")
            app.processEvents()
            assert not menu._pulse_timer.isActive()
            target.terminal._process_output_text("remote output")
            samples = []
            for _ in range(8):
                samples.append(marker().rgb())
                QTest.qWait(90)
            assert menu._pulse_timer.isActive()
            assert len(set(samples)) > 1
            with patch("main_window.play_notify_sound"):
                target._request_nav_attention(target.terminal)
            assert marker().name() == '#2ecc71'
            assert not menu._pulse_timer.isActive()
            target._clear_nav_attention()
            marker()
            assert menu._pulse_timer.isActive()
        finally:
            menu.close()
        assert not menu._pulse_timer.isActive()

    nav._show_folded_windows()
    inspect_menu(nav._folded_menu)


def test_rapid_switch_ignores_outdated_focus_callback(windows):
    app, (a, b) = windows
    a.nav_panel._switch_to_window(b)
    a.nav_panel._switch_to_window(a)
    app.processEvents()
    assert_keyboard_reaches(a.terminal)
    assert not b.terminal.hasFocus()


def test_deferred_focus_does_not_steal_back_from_another_window(windows):
    app, (a, b) = windows
    a.nav_panel._switch_to_window(b)
    a.activateWindow()
    app.processEvents()
    a.working_dir_combo.setFocus()
    app.processEvents()
    assert app.activeWindow() is a
    assert not b.terminal.hasFocus()


def press_nav_key(widget):
    if QApplication.platformName() == 'cocoa':
        from AppKit import (NSApplication, NSEvent, NSEventModifierFlagCommand,
                            NSEventTypeKeyDown, NSEventTypeKeyUp)
        import objc
        view = objc.objc_object(c_void_p=int(widget.window().winId()))
        native_app = NSApplication.sharedApplication()
        native_app.activateIgnoringOtherApps_(True)
        view.window().makeKeyAndOrderFront_(None)
        QTest.qWait(30)
        for kind in (NSEventTypeKeyDown, NSEventTypeKeyUp):
            event = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
                kind, (0, 0), NSEventModifierFlagCommand, 0,
                view.window().windowNumber(), None, '4', '4', False, 21)
            native_app.postEvent_atStart_(event, False)
        QTest.qWait(30)
    else:
        QTest.keyClick(widget, Qt.Key.Key_4, Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()


def test_fold_button_shows_live_shortcut_only_in_tooltip(windows, tmp_path, monkeypatch):
    from i18n import t

    app, (w, _) = windows
    monkeypatch.setenv('STELLAR_DATA_DIR', str(tmp_path))
    w._set_toolbar_window_switcher(False)
    MainWindow._set_navigator_dock_mode('embed')
    if not w.explorer_panel_visible:
        w._toggle_explorer_panel()
    MainWindow._set_embed_enabled_all(True)
    panel = w.nav_panel
    # Even with room to spare, only the action name belongs on the button.
    panel.setFixedWidth(800)
    action = w.shortcut_actions['toggle_navigator']
    assert action.shortcut() == QKeySequence('Ctrl+4')
    for configured in ('Ctrl+4', 'F8', ''):
        if configured != 'Ctrl+4':
            action.setShortcut(QKeySequence(configured))
        shortcut = QKeySequence(configured).toString(QKeySequence.SequenceFormat.NativeText)
        hint = t("toolbar.window_nav_tooltip")
        assert w.window_nav_checkbox.toolTip() == (f"{hint} ({shortcut})" if shortcut else hint)
        for folded in (True, False):
            panel.fold_button.setChecked(folded)
            app.processEvents()
            label = t('window.show_window_list' if folded else 'window.hide_window_list')
            button = panel.fold_button
            assert button.text() == label
            assert button.toolButtonStyle() != Qt.ToolButtonStyle.ToolButtonIconOnly
            assert button.toolTip() == (f'{label} ({shortcut})' if shortcut else label)
            assert button.accessibleName() == label
            assert button.accessibleDescription() == shortcut
            assert not panel.window_menu_button.toolTip()


def prepare_shortcut(window):
    if QApplication.platformName() == 'offscreen':
        # A pointer left over the folded navigator opens its popup on show.
        QCursor.setPos(window.terminal.mapToGlobal(window.terminal.rect().center()))
        QTest.mouseMove(window.terminal, window.terminal.rect().center())
        QTest.qWait(30)
    action = window.shortcut_actions['toggle_navigator']
    assert action in window._view_menu.actions()
    assert not action.autoRepeat()
    assert action.shortcut() == QKeySequence('Ctrl+4')
    QApplication.processEvents()
    window.raise_()
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window)
    window.terminal.setFocus()
    QApplication.processEvents()
    assert QApplication.focusWidget() is window.terminal


def test_shortcut_temporarily_reveals_disabled_sidebar(windows):
    app, (w, other) = windows
    MainWindow._set_navigator_dock_mode('embed')
    if w.explorer_panel_visible:
        w._toggle_explorer_panel()
    if w.git_panel_visible:
        w._toggle_git_panel()
    MainWindow._set_embed_enabled_all(False)
    w.nav_panel.fold_button.setChecked(True)
    other_visible = other.nav_panel.isVisible()
    prepare_shortcut(w)
    for expected in (True, False):
        press_nav_key(w.terminal)
        assert w.nav_panel_container.isVisible() == expected
        assert w.nav_panel.window_list.isVisible() == expected
        assert w.left_panel_container.isVisible() == expected
        assert not w._file_sidebar_open()
        assert not w.window_nav_checkbox.isChecked()
        assert other.nav_panel.isVisible() == other_visible
        assert_keyboard_reaches(w.terminal)


@pytest.mark.parametrize('folded', [False, True])
def test_closing_last_file_panel_reclaims_navigator_column(windows, folded):
    app, (host, peer) = windows
    MainWindow._set_navigator_dock_mode('embed')
    host._set_toolbar_window_switcher(False)
    MainWindow._set_embed_enabled_all(True)
    host.nav_panel.fold_button.setChecked(folded)
    if not peer.explorer_panel_visible:
        peer._toggle_explorer_panel()
    for visible, toggle in [('explorer_panel_visible', host._toggle_explorer_panel),
                            ('remote_panel_visible', host._toggle_remote_panel),
                            ('git_panel_visible', host._toggle_git_panel)]:
        if not getattr(host, visible):
            toggle()
        assert host.nav_panel.window_list.isVisible() != folded
        assert host.nav_panel.window_menu_button.isVisible() == folded
        toggle()
        app.processEvents()
        assert not host._file_sidebar_open()
        assert not host.left_panel_container.isVisible()
        assert host.sidebar_splitter.sizes()[0] == 0
        assert not peer.left_panel_container.isVisible()
        assert peer.sidebar_splitter.sizes()[0] == 0


def test_shared_fold_with_and_without_explorer(windows):
    import app_config
    app, wins = windows
    host, other = wins
    MainWindow._set_navigator_dock_mode('embed')
    host._set_toolbar_window_switcher(False)
    if not other.explorer_panel_visible:
        other._toggle_explorer_panel()
    if host._file_sidebar_open():
        if host.explorer_panel_visible:
            host._toggle_explorer_panel()
        elif host.git_panel_visible:
            host._toggle_git_panel()
        else:
            host._toggle_remote_panel()
    MainWindow._set_embed_enabled_all(True)
    other.nav_panel.fold_button.setChecked(True)
    prepare_shortcut(host)
    press_nav_key(host.terminal)
    third = MainWindow()
    wins.append(third)
    third.show()
    app.processEvents()
    assert host.nav_panel.window_list.isVisible()  # explicitly requested here
    assert not other.nav_panel.window_list.isVisible()
    assert third.nav_panel.window_list.isVisible() == third._file_sidebar_open()
    assert not app_config.read_config()['navigator_folded']
    other.nav_panel.fold_button.click()
    for win in wins:
        assert win.nav_panel.window_menu_button.isVisible() == win._file_sidebar_open()
        assert not win.nav_panel.window_list.isVisible()
    assert app_config.read_config()['navigator_folded']
    assert not host._file_sidebar_open()
    assert not other._file_sidebar_open()
    assert not host.left_panel_container.isVisible()
    assert not other.left_panel_container.isVisible()
    other._toggle_git_panel()
    assert other.nav_panel.window_menu_button.isVisible()
    assert not other.nav_panel.window_list.isVisible()


@pytest.mark.parametrize('enabled', [False, True])
def test_shortcut_preserves_open_explorer_and_plain_escape(windows, enabled):
    app, (w, other) = windows
    MainWindow._set_navigator_dock_mode('embed')
    if not w.explorer_panel_visible:
        w._toggle_explorer_panel()
    MainWindow._set_embed_enabled_all(enabled)
    w.nav_panel.fold_button.setChecked(True)
    other.nav_panel.fold_button.setChecked(True)
    prepare_shortcut(w)
    for expected in (True, False):
        press_nav_key(w.terminal)
        assert w.nav_panel.window_list.isVisible() == expected
        assert w.nav_panel.fold_button.isChecked() != expected
        assert w.nav_panel.fold_button.isVisible() == (not w.nav_panel.in_title_slot)
        assert w.window_nav_checkbox.isChecked()
        assert w.explorer_panel_container.isVisible()
        assert other.nav_panel.fold_button.isChecked() != expected
        w._view_menu.aboutToShow.emit()
        assert w.shortcut_actions['toggle_navigator'].isChecked() == expected
        assert_keyboard_reaches(w.terminal)
    w.shortcut_actions['toggle_navigator'].setShortcut(QKeySequence('Ctrl+J'))
    QTest.keyClick(w.terminal, Qt.Key.Key_J, Qt.KeyboardModifier.ControlModifier)
    app.processEvents()
    assert w.nav_panel.window_list.isVisible()
    with patch.object(w.terminal, '_backend', SimpleNamespace(is_running=True)), \
            patch.object(w.terminal, '_write_to_backend', return_value=True) as write:
        QTest.keyClick(w.terminal, Qt.Key.Key_Escape)
    write.assert_called_once_with(b'\x1b')
    assert w.nav_panel.window_list.isVisible()


def test_switching_file_panels_keeps_navigator_rows_and_side_by_side_editor(windows, tmp_path):
    app, (w, _) = windows
    MainWindow._set_navigator_dock_mode('embed')
    MainWindow._set_embed_enabled_all(True)
    if not w.explorer_panel_visible:
        w._toggle_explorer_panel()
    w.nav_panel.fold_button.setChecked(False)
    path = tmp_path / 'sample.txt'
    path.write_text('sample')
    w._window_cwd = str(tmp_path)
    w._explorer_split_horizontal = w._remote_split_horizontal = True
    w._open_file_in_editor(str(path))
    prepare_shortcut(w)
    row = w.nav_panel.window_list.currentItem()
    assert row is not None
    with patch.object(w, '_home_editor_hidden', wraps=w._home_editor_hidden) as rehome:
        for key, panel in ((Qt.Key.Key_2, w.git_panel_container),
                           (Qt.Key.Key_3, w.remote_panel_container),
                           (Qt.Key.Key_1, w.explorer_panel_container)):
            w.terminal.setFocus()
            QTest.keyClick(w.terminal, key, Qt.KeyboardModifier.ControlModifier)
            app.processEvents()
            assert panel.isVisible()
            assert w.nav_panel.window_list.currentItem() is row
            assert w._editor_placed_and_visible(w.main_splitter)
        rehome.assert_not_called()


def test_collapsed_editor_survives_panel_changes_and_reopens_in_visible_splitter(windows, tmp_path):
    app, (w, _) = windows
    w._explorer_split_horizontal = w._remote_split_horizontal = False
    if not w.explorer_panel_visible:
        w._toggle_explorer_panel()
    source = tmp_path / 'example.txt'
    source.write_text('example')
    w._window_cwd = str(tmp_path)
    w._open_file_in_editor(str(source))
    assert w._editor_placed_and_visible(w.explorer_splitter)
    w._toggle_editor_collapsed()
    for action, target in ((w._toggle_git_panel, w.main_splitter),
                           (w._switch_remote_view, w.remote_splitter),
                           (w._toggle_explorer_panel, w.explorer_splitter),
                           (w._toggle_explorer_panel, w.main_splitter)):
        action()
        app.processEvents()
        assert not w.editor_area.isVisible()
        w._toggle_editor_collapsed()
        assert w._editor_placed_and_visible(target)
        assert w.editor_area.active_pane.get_current_file() == str(source)
        w._toggle_editor_collapsed()
    w._open_file_in_editor(str(source))
    assert w._editor_placed_and_visible(w.main_splitter)


def test_startup_restores_float_and_quit_preserves_explicit_choice(windows, monkeypatch):
    from i18n import t

    app, (w, other) = windows
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'float')
    monkeypatch.setattr(MainWindow, '_global_window_navigator', None)
    with patch.object(MainWindow, '_persist_navigator_enabled') as persist:
        w._saved_navigator_enabled = False
        w._restore_navigator_on_startup()
        assert MainWindow._global_window_navigator is None
        w._saved_navigator_enabled = True
        w._restore_navigator_on_startup()
        panel = MainWindow._global_window_navigator
        assert (panel.isVisible() or panel._edge_tab.isVisible()) and other.window_nav_checkbox.isChecked()
        persist.assert_not_called()

        panel.close()
        assert not w.window_nav_checkbox.isChecked()
        persist.assert_called_once_with(False)
        action, = [a for a in w._view_menu.actions() if a.text() == t('window.show_floating')]
        action.trigger()
        assert MainWindow._global_window_navigator.isVisible()
        persist.assert_called_with(True)

        persist.reset_mock()
        with patch.object(QApplication, 'topLevelWidgets', return_value=[w]), patch.object(QTimer, 'singleShot'):
            w._quit_if_last_main_window()
        assert MainWindow._global_window_navigator is None
        persist.assert_not_called()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("docked", [False, True])
def test_startup_recovers_after_repeated_stage_switches(windows, monkeypatch, activate_test_window, docked):
    app, (w, _) = windows
    if app.platformName() != "cocoa":
        pytest.skip("macOS focus settling")
    activate_test_window(w)
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'float')
    monkeypatch.setattr(MainWindow, '_global_window_navigator', None)
    w._saved_navigator_enabled = True
    active = Qt.ApplicationState.ApplicationActive
    inactive = Qt.ApplicationState.ApplicationInactive
    with patch('app_config.read_config', return_value={'navigator_edge_auto_hide': True}), patch(
            'app_config.update_config'), patch('window_navigator.QCursor.pos',
                                              return_value=w.screen().availableGeometry().topLeft()):
        w._restore_navigator_on_startup()
        panel = MainWindow._global_window_navigator
        try:
            tab = panel._edge_tab
            # On multiple displays an uncovered terminal may legitimately
            # keep its handle visible in the background. Exercise hiding here.
            monkeypatch.setattr(tab, '_can_show_in_background', lambda: False)
            if docked:
                tab.stow(w.screen(), 'right', panel.frameGeometry())
            surface = tab if docked else panel
            native = w._native_ns_window(surface)
            focus = app.focusWindow()
            tab._application_state_changed(active)
            def rapid_switch():
                # Start the simulated rapid return at the inactive event.
                # A busy runner may resume the test outside the 250 ms window.
                tab._application_state_changed(inactive)
                tab._last_restore = time.monotonic()
                tab._application_state_changed(active)
                assert QSignalSpy(tab._focus_settle.timeout).wait(2500)

            def check_recovered():
                for _ in range(100):
                    if surface.isVisible() and native.isVisible():
                        break
                    QTest.qWait(25)
                assert surface.isVisible() and native.isVisible()
                assert app.focusWindow() is focus

            rapid_switch()
            assert surface.isVisible() and tab._restore_retried
            rapid_switch()
            assert not surface.isVisible() and tab._focus_recovery_pending
            check_recovered()
            assert tab.hover_timer.isActive() == docked

            # Exhaust the automatic budget, then interact without switching apps.
            tab._health_timer.stop()  # Deadline expired while inactive.
            rapid_switch()
            assert not surface.isVisible() and tab._waiting_for_input
            if docked:
                assert tab._health_timer.isActive()
            QTest.keyClick(w, Qt.Key.Key_Shift)
            check_recovered()
            assert not tab._waiting_for_input
            assert app.focusWindow() is focus
        finally:
            panel.close()


@pytest.mark.parametrize("docked,background", [(False, False), (True, False), (True, True)])
def test_startup_recovers_ordered_out_navigator(windows, monkeypatch, activate_test_window, docked, background):
    app, (w, _) = windows
    if app.platformName() != "cocoa":
        pytest.skip("AppKit can order out a window while Qt still marks it visible")
    activate_test_window(w)
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'float')
    monkeypatch.setattr(MainWindow, '_global_window_navigator', None)
    w._saved_navigator_enabled = True
    area = w.screen().availableGeometry()
    config = {'navigator_geometry': [area.right() - 319, area.top() + 80, 320, 240],
              'navigator_edge_auto_hide': docked}
    with patch('app_config.read_config', return_value=config), patch('app_config.update_config'), patch(
            'window_navigator.QCursor.pos', return_value=area.topLeft()):
        w._restore_navigator_on_startup()
        panel = MainWindow._global_window_navigator
        try:
            tab = panel._edge_tab
            assert (tab.docked_edge == 'right') == docked
            surface = tab if docked else panel
            native = w._native_ns_window(surface)
            QTest.qWait(100)
            assert native.isVisible()
            position = surface.pos()
            focus = app.focusWindow()
            native.orderOut_(None)
            assert surface.isVisible() and not native.isVisible()
            if background:
                # A check that expires in the background must not order the
                # handle in until the terminal returns to the foreground.
                with patch.object(QApplication, 'applicationState', return_value=Qt.ApplicationState.ApplicationInactive):
                    QTest.qWait(850)
                    assert not native.isVisible()
                panel._sync_floating_visibility(Qt.ApplicationState.ApplicationActive)
            for _ in range(30):
                QTest.qWait(50)
                if native.isVisible():
                    break
            assert native.isVisible()
            assert surface.pos() == position
            assert app.focusWindow() is focus

            if docked and not background:
                # Restoring additional workspace windows can order the handle
                # out again while the first native recovery is still recent.
                native.orderOut_(None)
                for _ in range(30):
                    QTest.qWait(50)
                    if native.isVisible():
                        break
                assert surface.isVisible() and native.isVisible()
                assert surface.pos() == position and app.focusWindow() is focus
                assert not panel.isVisible() and tab.hover_timer.isActive()

                # A persistent rejection must not cause a timer-driven fight.
                native.orderOut_(None)
                for _ in range(30):
                    QTest.qWait(50)
                    if tab._waiting_for_input:
                        break
                assert not native.isVisible() and tab._waiting_for_input
                assert not tab._visibility_check.isActive()
                QTest.keyClick(w, Qt.Key.Key_Shift)
                for _ in range(40):
                    QTest.qWait(50)
                    if native.isVisible():
                        break
                assert native.isVisible() and app.focusWindow() is focus
                assert not tab._waiting_for_input
            panel.hide()
            QTest.qWait(800)
            assert not native.isVisible() and not panel.navigator_visible()
        finally:
            panel.close()


def test_handle_health_reset_and_edge_wake(windows, monkeypatch, activate_test_window):
    from i18n import t

    app, (w, _) = windows
    if not WindowNavigatorPanel.supports_screen_edge_hiding():
        pytest.skip("Compositor places floating windows")
    activate_test_window(w)
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'float')
    monkeypatch.setattr(MainWindow, '_global_window_navigator', None)
    w._saved_navigator_enabled = True
    area = w.screen().availableGeometry()
    config = {'navigator_geometry': [area.left(), area.top() + 80, 320, 240],
              'navigator_edge_auto_hide': True}
    with patch('app_config.read_config', return_value=config), patch('app_config.update_config') as save, patch(
            'window_navigator.QCursor.pos', return_value=area.center()) as pointer:
        w._restore_navigator_on_startup()
        panel = MainWindow._global_window_navigator
        try:
            tab = panel._edge_tab
            QTest.qWait(100)
            focus = app.focusWindow()
            original = tab.geometry()
            assert tab.docked_edge == 'left' and tab._health_timer.isActive()
            with patch.object(tab, 'destroy', wraps=tab.destroy) as rebuild:
                for _ in range(30):
                    tab.move(area.center())
                    tab._check_handle_health()
                    assert tab.geometry() == original
                    tab.hover_timer.stop()
                    tab._check_handle_health()
                    assert tab.hover_timer.isActive()
                rebuild.assert_not_called()
            action, = (a for a in w._menu_owned_actions if a.text() == t('window.reset_handle'))
            action.trigger()
            assert tab.docked_edge == 'right' and tab.docked_screen == w.screen()
            assert tab.geometry().right() == area.right()
            assert save.call_args.args[0]['navigator_dock_edge'] == 'right'
            assert app.focusWindow() is focus and not panel.isVisible()
            # Even with Qt hidden and hover polling stopped, crossing the old
            # handle wakes it. A stationary cursor and a drag must not.
            tab.hover_timer.stop()
            QWidget.setVisible(tab, False)
            # A health check can exhaust retries before the exposure timer fires.
            tab._visibility_check.start()
            tab._wait_for_input()
            assert not tab._visibility_check.isActive()
            assert tab._edge_wake.isActive()
            tab._handle_recheck.stop()
            with patch.object(tab, '_show_at_edge') as rejected, patch.object(tab, 'destroy', wraps=tab.destroy) as recreate:
                with patch.object(QApplication, 'applicationState', return_value=Qt.ApplicationState.ApplicationInactive):
                    tab._check_handle_health()
                    recreate.assert_not_called()
                for _ in range(100):
                    tab._check_handle_health()
                recreate.assert_called_once()
                rejected.assert_called_once_with(tab)
                assert tab._failure_button is not None and tab._failure_button.isVisible()
            tab._check_edge_wake()
            assert not panel.isVisible()
            pointer.return_value = tab.geometry().center()
            with patch.object(tab, 'mouse_buttons_down', return_value=True):
                tab._check_edge_wake()
            tab._check_edge_wake()
            assert not panel.isVisible()
            pointer.return_value = area.center()
            tab._check_edge_wake()
            pointer.return_value = tab.geometry().center()
            tab._check_edge_wake()
            assert panel.isVisible() and not tab.isVisible()
            assert tab._failure_button is None
            assert not tab._edge_wake.isActive() and not tab._health_timer.isActive()
            panel.hide()
            assert w._resettable_navigator() is None
            action.trigger()
            tab._check_handle_health()
            assert not panel.navigator_visible()
        finally:
            panel.close()


@pytest.mark.parametrize("loss", ["native", "qt", "disabled", "persistent"])
def test_stowed_handle_recovers_after_startup_burst(windows, monkeypatch, activate_test_window, loss):
    app, (w, _) = windows
    if app.platformName() != "cocoa":
        pytest.skip("AppKit ordering")
    activate_test_window(w)
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'float')
    monkeypatch.setattr(MainWindow, '_global_window_navigator', None)
    w._saved_navigator_enabled = True
    area = w.screen().availableGeometry()
    config = {'navigator_geometry': [area.right() - 319, area.top() + 80, 320, 240],
              'navigator_edge_auto_hide': True}
    with patch('app_config.read_config', return_value=config), patch('app_config.update_config'), patch(
            'window_navigator.QCursor.pos', return_value=area.topLeft()):
        w._restore_navigator_on_startup()
        panel = MainWindow._global_window_navigator
        try:
            tab = panel._edge_tab
            QTest.qWait(100)
            native = w._native_ns_window(tab)
            position, focus = tab.pos(), app.focusWindow()
            assert native.isVisible()
            if loss == "qt":
                tab._handle_retries = 2
                QWidget.setVisible(tab, False)
                tab.check_edge_hover()
                assert not tab.hover_timer.isActive()
            else:
                tab._native_recovery_times["handle"] = [time.monotonic()] * 2
                native.orderOut_(None)
                tab._check_native_visibility()
            assert tab._waiting_for_input and tab._handle_recheck.isActive()
            if loss == "disabled":
                panel.hide()
                assert not tab._handle_recheck.isActive()
                QTest.qWait(1800)
                assert not native.isVisible() and not panel.navigator_visible()
                return
            if loss == "persistent":
                tab._handle_recheck.stop()
                tab._recheck_stowed_handle()
                native.orderOut_(None)
                QTest.qWait(2600)
                assert not native.isVisible() and tab._waiting_for_input
                assert not tab._handle_recheck.isActive()
                # Only the slow health check may replace the missing surface.
                previous_id = native.windowNumber()
                for _ in range(80):
                    QTest.qWait(50)
                    if w._native_ns_window(tab).isVisible():
                        break
                restored = w._native_ns_window(tab)
                assert restored.isVisible() and restored.windowNumber() != previous_id
                assert tab.pos() == position and app.focusWindow() is focus
                assert not panel.isVisible() and tab.hover_timer.isActive()
                return
            for _ in range(80):
                QTest.qWait(50)
                if not tab._waiting_for_input and native.isVisible() and tab.hover_timer.isActive():
                    break
            assert native.isVisible() and tab.isVisible() and tab.hover_timer.isActive()
            assert not panel.isVisible() and not tab._waiting_for_input
            assert tab.pos() == position and app.focusWindow() is focus
        finally:
            panel.close()


@pytest.mark.parametrize('edge', ['left', 'right'])
def test_startup_restores_handle_without_showing_panel(windows, monkeypatch, edge, activate_test_window):
    _, (w, _) = windows
    activate_test_window(w)
    area = w.screen().availableGeometry()
    outside = QPoint(area.right() if edge == 'left' else area.left(), area.center().y())
    x = area.left() if edge == 'left' else area.right() - 319
    config = {'navigator_geometry': [x, area.center().y() - 100, 320, 200],
              'navigator_edge_auto_hide': True}
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'float')
    monkeypatch.setattr(MainWindow, '_global_window_navigator', None)
    w._saved_navigator_enabled = True
    inside = QPoint(x + 150, area.center().y())
    with patch('app_config.read_config', return_value=config), patch('app_config.update_config'), patch(
            'window_navigator.QCursor.pos', return_value=inside) as pointer:
        with patch.object(WindowNavigatorPanel, 'show', autospec=True) as show:
            w._restore_navigator_on_startup()
            show.assert_not_called()
        nav = MainWindow._global_window_navigator
        try:
            activate_test_window(w)
            tab = nav._edge_tab
            QTest.qWait(100)
            assert not nav.isVisible() and tab.isVisible()
            assert tab.docked_edge == edge
            assert w.window_nav_checkbox.isChecked()
            original = tab.geometry()
            assert (original.width(), original.height()) == (tab.THICKNESS, tab.LENGTH)
            pointer.return_value = original.center()
            tab.check_edge_hover()
            assert nav.isVisible() and not tab.isVisible()
            assert tab.edge() == edge
            pointer.return_value = outside
            with patch('window_navigator.time.monotonic', return_value=10.0) as now:
                tab.check_pointer()
                assert nav.isVisible()
                now.return_value += 0.13
                tab.check_pointer()
            assert not nav.isVisible() and tab.isVisible()
            assert tab.geometry() == original
            w._show_floating_navigator()
            tab.check_pointer()
            assert nav.isVisible() and tab.wait_for_visit
            pointer.return_value = nav.frameGeometry().center()
            tab.check_pointer()
            pointer.return_value = outside
            tab.check_pointer()
            assert tab.isVisible() and not nav.isVisible()
        finally:
            nav.close()


def test_shortcut_from_floating_search_returns_to_last_terminal(windows):
    app, (w, other) = windows
    MainWindow._set_navigator_dock_mode('float')
    try:
        w.window_nav_checkbox.setChecked(False)
        prepare_shortcut(w)
        press_nav_key(w.terminal)
        nav = MainWindow._global_window_navigator
        assert nav.isVisible()
        assert_keyboard_reaches(w.terminal)
        prepare_shortcut(other)
        if nav._passive_clicks:
            QTest.mouseClick(nav.search_input, Qt.MouseButton.LeftButton)
        else:
            nav.activateWindow()
            nav.search_input.setFocus()
        assert QTest.qWaitForWindowActive(nav)
        assert nav.search_input.hasFocus()
        press_nav_key(nav.search_input)
        assert not nav.isVisible()
        assert_keyboard_reaches(other.terminal)
        press_nav_key(other.terminal)
        assert nav.isVisible()
        assert_keyboard_reaches(other.terminal)
    finally:
        MainWindow._set_navigator_dock_mode('embed')


@pytest.mark.parametrize(('enabled', 'close_with'), [(False, 'shortcut'), (True, 'shortcut'),
                                                    (True, 'peer_fold'), (True, 'disable')])
def test_sidebar_preview_restores_editor_and_log_widths(windows, tmp_path, enabled, close_with):
    app, (w, peer) = windows
    MainWindow._set_navigator_dock_mode('embed')
    if w.explorer_panel_visible:
        w._toggle_explorer_panel()
    if w.git_panel_visible:
        w._toggle_git_panel()
    if close_with == 'peer_fold' and not peer.explorer_panel_visible:
        peer._toggle_explorer_panel()
    MainWindow._set_embed_enabled_all(enabled)
    path = tmp_path / 'sample.txt'
    path.write_text('sample')
    w._explorer_split_horizontal = True
    w._open_file_in_editor(str(path))
    if not w.log_panel_visible:
        w._toggle_log_panel()
    w.resize(1300, 700)
    prepare_shortcut(w)
    editor = w.editor_area.active_pane.editor
    editor.setFocus()
    # Finish the focus-driven editor/terminal spring before the manual resize.
    QTest.qWait(450)
    w.main_splitter.setSizes([375, 610, 195])
    before = w.main_splitter.sizes()
    press_nav_key(editor)
    assert w.nav_panel.isVisible()
    assert app.focusWidget() is editor
    if close_with == 'disable':
        peer.window_nav_checkbox.click()
        app.processEvents()
    elif close_with == 'peer_fold':
        peer.nav_panel.fold_button.click()
        app.processEvents()
    else:
        press_nav_key(editor)
    assert w.main_splitter.sizes() == before
    assert app.focusWidget() is editor


def test_shortcut_settings_can_record_modified_escape(windows):
    from dialogs import ShortcutSettingsDialog
    _, (w, _) = windows
    settings = ShortcutSettingsDialog(w._SHORTCUT_SPECS, {'toggle_navigator': 'F8'}, w)
    button = settings._buttons['toggle_navigator']
    try:
        settings.setModal(True)
        settings.show()
        settings.activateWindow()
        button.setFocus()
        QApplication.processEvents()
        for key, modifiers, expected in (
            (Qt.Key.Key_Escape, Qt.KeyboardModifier.ControlModifier, 'Ctrl+Esc'),
            (Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier, 'Ctrl+Esc'),
            (Qt.Key.Key_Backspace, Qt.KeyboardModifier.NoModifier, ''),
        ):
            button.click()
            QTest.keyClick(button, key, modifiers)
            assert settings.get_shortcuts()['toggle_navigator'] == expected
    finally:
        settings.close()


@pytest.mark.parametrize("modifier", [None, "Alt"])
def test_number_shortcut_follows_displayed_order_from_terminal(windows, activate_test_window, modifier):
    app, (first, second) = windows
    nav = first.nav_panel
    if modifier:
        # Exercise the Linux/Windows gesture even on a macOS test host.
        nav.bind_number_shortcuts(first, modifier, [])
        first.shortcut_actions["focus_tab_1"].setShortcut(QKeySequence())
    nav._sort_mode = 'manual'
    nav._persisted_order = [second._workspace_id, first._workspace_id]
    nav._force_refresh()
    assert nav.window_list.item(0).text().startswith('1. ')
    assert nav._resolve_window(nav.window_list.item(0)) is second
    activate_test_window(first)
    first.terminal.setFocus()
    app.processEvents()
    key = nav._number_shortcuts[1].key()[0]
    QTest.keyClick(first.terminal, key.key(), key.keyboardModifiers())
    app.processEvents()
    wait_for_keyboard_focus(second.terminal)
    assert_keyboard_reaches(second.terminal)


def focus_floating_search(nav, activate_test_window):
    # Keep the panel away from restored screen edges during the click.
    nav.move(nav.screen().availableGeometry().center() - nav.rect().center())
    nav.show_floating()
    if QApplication.platformName() == 'cocoa':
        # A nonactivating panel takes text focus through the search field.
        import objc
        from AppKit import NSApp, NSEvent, NSEventTypeLeftMouseDown, NSEventTypeLeftMouseUp
        view = objc.objc_object(c_void_p=int(nav.winId()))
        pos = nav.search_input.mapTo(nav, nav.search_input.rect().center())
        point = view.convertPoint_toView_((pos.x(), pos.y()), None)
        for kind in (NSEventTypeLeftMouseDown, NSEventTypeLeftMouseUp):
            event = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                kind, point, 0, 1, view.window().windowNumber(), None, 1, 1, 1.0)
            NSApp.sendEvent_(event)
    elif nav._passive_clicks:
        QTest.mouseClick(nav.search_input, Qt.MouseButton.LeftButton)
        assert QTest.qWaitForWindowActive(nav)
    else:
        activate_test_window(nav)
        nav.search_input.setFocus()
    wait_for_keyboard_focus(nav.search_input)


@pytest.mark.parametrize("embedded", [False, True])
def test_search_keyboard_selects_visible_windows(windows, activate_test_window, embedded):
    app, (first, second) = windows
    activate_test_window(first)
    nav = WindowNavigatorPanel(parent=first if embedded else None, embedded=embedded, pin_to=first if embedded else None)
    try:
        if embedded:
            nav.set_folded(False)
            nav.show()
            nav.search_input.setFocus()
        else:
            focus_floating_search(nav, activate_test_window)
        app.processEvents()
        first.setWindowTitle("Orchard North")
        second.setWindowTitle("Orchard South")
        nav._compact_mode = False
        nav._sort_mode = 'name'
        nav._force_refresh()
        nav.select_window(first)
        edit = nav.search_input
        listing = nav.window_list
        switched = QSignalSpy(nav.window_switch_requested)
        edit.setText("South")
        assert nav._resolve_window(listing.currentItem()) is second
        edit.setText("absent-orchard")
        assert nav._no_matches.isVisible()
        assert listing.currentItem() is None
        QTest.keyClick(edit, Qt.Key.Key_Return)
        assert not switched
        edit.setText("Orchard")
        assert not nav._no_matches.isVisible()
        assert nav._resolve_window(listing.currentItem()) is first
        QTest.keyClick(edit, Qt.Key.Key_Down)
        assert nav._resolve_window(listing.currentItem()) is second
        QTest.keyClick(edit, Qt.Key.Key_Up)
        assert nav._resolve_window(listing.currentItem()) is first
        QTest.keyClick(edit, Qt.Key.Key_Down)
        assert not switched
        QTest.keyClick(edit, Qt.Key.Key_Return)
        assert len(switched) == 1 and switched[0][0] is second
        wait_for_keyboard_focus(second.terminal)
        assert_keyboard_reaches(second.terminal)
        wait_for_search_completion(nav)
        assert edit.text() == ("Orchard" if embedded else "")
    finally:
        nav.close()
        nav.deleteLater()


def test_floating_result_clears_only_after_success(windows, activate_test_window):
    app, (first, second) = windows
    activate_test_window(first)
    nav = WindowNavigatorPanel()
    try:
        focus_floating_search(nav, activate_test_window)
        first.setWindowTitle("Glacier")
        second.setWindowTitle("Lagoon")
        nav._compact_mode = False
        nav._force_refresh()
        edit = nav.search_input
        listing = nav.window_list
        edit.setText("Lagoon")
        target = listing.currentItem()
        assert nav._resolve_window(target) is second
        with patch.object(nav, '_activate_window'):
            nav._on_item_clicked(target)
            QTest.qWait(60)
            assert edit.text() == "Lagoon"
            edit.setText("Glacier")
            activate_test_window(second)
            QTest.qWait(80)
            assert edit.text() == "Glacier"
        focus_floating_search(nav, activate_test_window)
        app.processEvents()
        rect = listing.visualItemRect(listing.currentItem())
        QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
        wait_for_activated_terminal(first.terminal)
        wait_for_search_completion(nav)
        assert not edit.text(), (
            app.activeWindow() is first, app.focusWindow() is first.windowHandle(),
            app.focusWidget() is first.terminal, nav._pending_search is not None,
        )
        assert not any(listing.isRowHidden(i) for i in range(listing.count()))
        assert nav._resolve_window(listing.currentItem()) is first
    finally:
        nav.close()
        nav.deleteLater()


def test_floating_search_restores_minimized_result(windows, activate_test_window):
    _, (source, target) = windows
    activate_test_window(target)
    target.setWindowTitle('Map room')
    target.showMinimized()
    activate_test_window(source)
    nav = WindowNavigatorPanel()
    try:
        focus_floating_search(nav, activate_test_window)
        nav._compact_mode = False
        nav._force_refresh()
        nav.search_input.setText('Map room')
        assert nav._resolve_window(nav.window_list.currentItem()) is target
        QTest.keyClick(nav.search_input, Qt.Key.Key_Return)
        if target.isMinimized():
            assert nav.search_input.text() == 'Map room'
        for _ in range(180):
            if not nav.search_input.text():
                break
            QTest.qWait(20)
        assert not target.isMinimized() and not nav.search_input.text()
        wait_for_activated_terminal(target.terminal)
    finally:
        nav.close()
        nav.deleteLater()


def test_search_escape_clears_then_stows(windows, activate_test_window):
    app, (first, _) = windows
    activate_test_window(first)
    nav = WindowNavigatorPanel()
    try:
        focus_floating_search(nav, activate_test_window)
        nav.select_window(first)
        nav._edge_tab.auto_hide = True
        nav.move(first.screen().availableGeometry().topLeft())
        app.processEvents()
        nav.search_input.setText('no-matching-window')
        QTest.keyClick(nav.search_input, Qt.Key.Key_Escape)
        assert not nav.search_input.text() and nav.isVisible()
        QTest.keyClick(nav.search_input, Qt.Key.Key_Escape)
        assert not nav.isVisible() and nav.navigator_visible()
        if nav.supports_screen_edge_hiding():
            assert nav._edge_tab.isVisible()
        wait_for_keyboard_focus(first.terminal)
    finally:
        nav.close()
        nav.deleteLater()


def test_escape_undocked_search_can_reopen(windows, activate_test_window, monkeypatch):
    _, (first, _) = windows
    activate_test_window(first)
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'float')
    nav = WindowNavigatorPanel()
    monkeypatch.setattr(MainWindow, '_global_window_navigator', nav)
    try:
        nav._edge_tab.auto_hide = False
        focus_floating_search(nav, activate_test_window)
        nav.select_window(first)
        QTest.keyClick(nav.search_input, Qt.Key.Key_Escape)
        assert not nav.isVisible() and nav.navigator_visible()
        wait_for_keyboard_focus(first.terminal)
        first._toggle_window_navigator()
        assert nav.isVisible()
    finally:
        nav.close()
        nav.deleteLater()


def test_escape_search_folds_sidebar_and_dismisses_preview(windows, activate_test_window):
    app, (first, _) = windows
    activate_test_window(first)
    MainWindow._set_navigator_dock_mode('embed')
    if not first.explorer_panel_visible:
        first._toggle_explorer_panel()
    MainWindow._set_embed_enabled_all(True)
    nav = first.nav_panel
    nav.fold_button.setChecked(False)
    app.processEvents()
    nav.search_input.setFocus()
    QTest.keyClick(nav.search_input, Qt.Key.Key_Escape)
    assert nav.fold_button.isChecked() and nav.navigator_body.isHidden()
    wait_for_keyboard_focus(first.terminal)
    first._toggle_explorer_panel()
    first._toggle_window_navigator()
    app.processEvents()
    assert first._nav_sidebar_preview and nav.search_input.isVisible()
    nav.search_input.setFocus()
    QTest.keyClick(nav.search_input, Qt.Key.Key_Escape)
    assert not first._nav_sidebar_preview and not first.left_panel_container.isVisible()
    wait_for_keyboard_focus(first.terminal)


def test_number_shortcut_from_floating_search(windows, activate_test_window):
    _, (first, second) = windows
    activate_test_window(first)
    first._open_floating_navigator(wait_for_visit=False)
    nav = MainWindow._global_window_navigator
    try:
        nav._force_refresh()
        number = nav._cached_windows.index(second) + 1
        nav.search_input.setText("absent-project")
        focus_floating_search(nav, activate_test_window)
        key = nav._number_shortcuts[number].key()[0]
        QTest.keyClick(nav.search_input, key.key(), key.keyboardModifiers())
        wait_for_keyboard_focus(second.terminal)
        assert_keyboard_reaches(second.terminal)
        nav._switch_by_number(9)
        assert_keyboard_reaches(second.terminal)
    finally:
        nav.close()


@pytest.mark.parametrize("minimized", [False, True])
def test_cycle_shortcuts_from_floating_search_follow_viewed_window_and_live_bindings(
    windows, activate_test_window, minimized,
):
    _, (first, second) = windows
    for window in (first, second):
        activate_test_window(window)
        window.terminal.setFocus()
        wait_for_activated_terminal(window.terminal)
    previous = second.shortcut_actions["prev_window"]
    second._open_floating_navigator(wait_for_visit=False)
    nav = MainWindow._global_window_navigator
    try:
        nav._sort_mode = "manual"
        nav._persisted_order = [first._workspace_id, second._workspace_id]
        nav._force_refresh()
        if minimized:
            first.showMinimized()
            assert first.isMinimized()
        focus_floating_search(nav, activate_test_window)
        QTest.keyClicks(nav.search_input, "fictional")
        switched = QSignalSpy(previous.triggered)
        press_cmd_shift_arrow(nav.search_input, Qt.Key.Key_Up)
        assert len(switched) == 1
        wait_for_activated_terminal(first.terminal)
        assert not first.isMinimized()
        assert nav.window_list.viewed_window_id == id(first)

        focus_floating_search(nav, activate_test_window)
        first.shortcut_actions["next_window"].setShortcut(QKeySequence("F7"))
        QTest.keyClick(nav.search_input, Qt.Key.Key_F7)
        wait_for_activated_terminal(second.terminal)
        assert nav.window_list.viewed_window_id == id(second)
        assert nav.search_input.text() == "fictional"
    finally:
        nav.close()


def test_quick_launch_appends_windows_after_manual_order(windows, tmp_path):
    app, (first, second) = windows
    nav = first.nav_panel
    nav._set_sort_mode('manual')
    expected = list(nav._cached_windows)
    children = []
    try:
        for name in ('project-b', 'project-a'):
            directory = tmp_path / name
            directory.mkdir()
            with patch.object(first, '_start_session'):
                first._quick_launch_with_dir(str(directory), detach=True)
            app.processEvents()
            child, = set(nav._visible_main_windows(app)) - set(expected)
            children.append(child)
            expected.append(child)
            # Qt can enumerate the newest window first after activation.
            with patch.object(WindowNavigatorPanel, '_visible_main_windows',
                              return_value=list(reversed(expected))):
                nav._force_refresh()
                assert nav._cached_windows == expected
    finally:
        for child in children:
            child._force_closing = True
            child.close()
            child.deleteLater()


def test_reordering_one_screen_preserves_other_window_numbers(windows, monkeypatch):
    from PyQt6.QtCore import QModelIndex

    app, (first, middle) = windows
    last = MainWindow()
    try:
        last.show()
        app.processEvents()
        for window, screen in ((first, "left"), (middle, "right"), (last, "left")):
            monkeypatch.setattr(window, "_screen_key", lambda key=screen: key)
        nav = first.nav_panel
        nav._sort_mode = 'time'
        nav._force_refresh()
        assert nav._cached_windows == [first, middle, last]
        assert nav.window_list.count() == 2
        assert nav.window_list.model().moveRow(QModelIndex(), 1, QModelIndex(), 0)
        app.processEvents()
        for window in (first, middle, last):
            assert window.nav_panel._cached_windows == [last, middle, first]
        middle.hide()
        nav._force_refresh()
        assert nav.window_list.model().moveRow(QModelIndex(), 1, QModelIndex(), 0)
        app.processEvents()
        middle.show()
        nav._force_refresh()
        assert nav._cached_windows == [first, middle, last]
    finally:
        last._force_closing = True
        last.close()
        last.deleteLater()


def test_equal_window_names_keep_their_numbers(windows):
    _, (first, second) = windows
    nav = first.nav_panel
    for window in (first, second):
        window.setWindowTitle("Sample project")
    nav._set_sort_mode('name')
    with patch.object(nav, '_visible_main_windows', return_value=[second, first]):
        nav._force_refresh()
        assert nav._cached_windows == [first, second]


def test_number_shortcuts_through_close_and_reopen(windows, activate_test_window):
    app, initial = windows
    expected = list(initial)
    extra = []
    nav = initial[0].nav_panel
    nav._set_sort_mode('time')
    nav._set_sort_mode('manual')

    def append_window():
        window = MainWindow()
        extra.append(window)
        window.show()
        app.processEvents()
        expected.append(window)

    def check_keys():
        owner = expected[-1]
        activate_test_window(owner)
        owner.terminal.setFocus()
        app.processEvents()
        for number in range(9, 0, -1):
            owner.nav_panel._force_refresh()
            row = owner.nav_panel.window_list.item(number - 1)
            target = expected[number - 1]
            assert row.text().startswith(f"{number}. ")
            assert owner.nav_panel._resolve_window(row) is target
            key = owner.nav_panel._number_shortcuts[number].key()[0]
            QTest.keyClick(owner.terminal, key.key(), key.keyboardModifiers())
            app.processEvents()
            assert_keyboard_reaches(target.terminal)
            owner = target

    try:
        for _ in range(8):
            append_window()
        check_keys()
        closed = expected.pop(4)
        closed._force_closing = True
        closed.close()
        extra.remove(closed)
        append_window()
        check_keys()
    finally:
        for window in extra:
            if window.isVisible():
                window._force_closing = True
                window.close()
            window.deleteLater()


def test_filtered_drag_keeps_hidden_window_number(windows):
    from PyQt6.QtCore import QModelIndex

    app, (first, middle) = windows
    last = MainWindow()
    try:
        last.show()
        app.processEvents()
        nav = first.nav_panel
        nav._set_sort_mode('time')
        for window, title in ((first, 'Sample Alpha'), (middle, 'Other'), (last, 'Sample Beta')):
            window.setWindowTitle(title)
        nav._compact_mode = False
        nav._force_refresh()
        nav.search_input.setText('Sample')
        assert [nav.window_list.item(i).isHidden() for i in range(3)] == [False, True, False]
        assert nav.window_list.model().moveRow(QModelIndex(), 2, QModelIndex(), 0)
        app.processEvents()
        nav.search_input.clear()
        assert nav._cached_windows == [last, middle, first]
    finally:
        last._force_closing = True
        last.close()
        last.deleteLater()


@pytest.mark.parametrize("mode", ["embed", "float"])
def test_search_windows_shortcut(windows, activate_test_window, mode):
    _, (first, second) = windows
    MainWindow._set_navigator_dock_mode(mode)
    try:
        activate_test_window(first)
        first.terminal.setFocus()
        wait_for_keyboard_focus(first.terminal)
        action = first.shortcut_actions["search_windows"]
        assert action.shortcut() == QKeySequence("Ctrl+Shift+P")
        key = action.shortcut()[0]
        QTest.keyClick(first.terminal, key.key(), key.keyboardModifiers())
        nav = first.nav_panel if mode == "embed" else MainWindow._global_window_navigator
        edit = nav.search_input
        wait_for_keyboard_focus(edit)
        QTest.keyClicks(edit, "orchard")
        QTest.keyClick(edit, key.key(), key.keyboardModifiers())
        assert edit.selectedText() == "orchard"
        QTest.keyClick(edit, Qt.Key.Key_Escape)
        wait_for_keyboard_focus(first.terminal)
        assert not edit.text() and not edit.isVisible()
        action.setShortcut(QKeySequence("F7"))
        QTest.keyClick(first.terminal, Qt.Key.Key_F7)
        wait_for_keyboard_focus(edit)
        first.setWindowTitle("Orchard North")
        second.setWindowTitle("Orchard South")
        nav._compact_mode = False
        nav._force_refresh()
        QTest.keyClicks(edit, "south")
        QTest.keyClick(edit, Qt.Key.Key_Return)
        wait_for_activated_terminal(second.terminal)
    finally:
        MainWindow._set_navigator_dock_mode("embed")


def test_search_keyboard_ignores_stationary_pointer(windows, activate_test_window):
    app, (first, _) = windows
    activate_test_window(first)
    nav = WindowNavigatorPanel()
    try:
        focus_floating_search(nav, activate_test_window)
        nav._force_refresh()
        listing = nav.window_list
        listing.setCurrentRow(0)
        top, bottom = listing.item(0), listing.item(1)
        app.processEvents()
        assert listing.isVisible()

        from PyQt6.QtGui import QMouseEvent

        viewport = listing.viewport()
        point = listing.visualItemRect(top).center()

        def move_to(global_point):
            event = QMouseEvent(QEvent.Type.MouseMove, QPointF(viewport.mapFromGlobal(global_point)),
                                QPointF(global_point), Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                                Qt.KeyboardModifier.NoModifier)
            app.sendEvent(viewport, event)

        move_to(viewport.mapToGlobal(point))
        assert nav._hovered_item is top
        QTest.keyClick(nav.search_input, Qt.Key.Key_Down)
        listing.itemEntered.emit(top)
        move_to(nav._keyboard_pointer)
        assert listing.currentItem() is bottom
        assert nav._hovered_item is None
        assert top.background().style() == Qt.BrushStyle.NoBrush
        target = viewport.mapToGlobal(point)
        move_to(target if target != nav._keyboard_pointer else target + QPoint(6, 0))
        assert nav._hovered_item is top
        assert top.background().style() != Qt.BrushStyle.NoBrush
        QTest.keyClicks(nav.search_input, "orchard")
        assert nav._hovered_item is None
    finally:
        nav.close()
        nav.deleteLater()


def test_search_windows_preview_and_existing_binding(windows, activate_test_window, monkeypatch):
    _, (first, _) = windows
    MainWindow._set_navigator_dock_mode("embed")
    if first.explorer_panel_visible:
        first._toggle_explorer_panel()
    if first.git_panel_visible:
        first._toggle_git_panel()
    MainWindow._set_embed_enabled_all(False)
    first.nav_panel.fold_button.setChecked(True)
    activate_test_window(first)
    monkeypatch.setattr(first, "_custom_shortcuts", {"history": "Ctrl+Shift+P"})
    assert first._effective_shortcut("search_windows", "Ctrl+Shift+P") == ""
    first._search_windows()
    wait_for_keyboard_focus(first.nav_panel.search_input)
    assert first._nav_sidebar_preview and not first.nav_embed_enabled
    QTest.keyClick(first.nav_panel.search_input, Qt.Key.Key_Escape)
    wait_for_keyboard_focus(first.terminal)
    assert not first.left_panel_container.isVisible()
    assert first.nav_panel.fold_button.isChecked()


@pytest.mark.parametrize('side', ['top', 'right', 'bottom', 'left'])
def test_background_handle_tracks_rows_without_mouse_events(windows, side):
    app, _ = windows
    nav = WindowNavigatorPanel()
    edge = nav._edge_tab
    screen = nav.screen()
    inactive = Qt.ApplicationState.ApplicationInactive
    try:
        nav.show()
        with patch('window_navigator._navigator_cursor_pos', return_value=screen.geometry().center()) as cursor:
            edge.stow(screen, side, nav.frameGeometry())
            # Keep MainWindow's native setup on the real Qt backend. Offscreen
            # window IDs are not NSView pointers.
            with patch('window_navigator.QApplication', wraps=QApplication) as qt, patch.object(
                    edge, "_can_show_in_background", return_value=True), patch(
                    'window_navigator._configure_passive_panel'):
                qt.applicationState.return_value = inactive
                qt.platformName.return_value = 'cocoa'
                qt.screens.return_value = [screen, screen]
                nav._sync_floating_visibility(inactive)
                cursor.return_value = edge.geometry().center()
                edge._poll_edge()
                assert nav.isVisible() and edge.timer.isActive()
                nav._force_refresh()
                listing = nav.window_list
                listing.setCurrentRow(0)
                selected, target = listing.item(0), listing.item(1)
                original = selected.background()
                focus = app.focusWidget()
                cursor.return_value = listing.viewport().mapToGlobal(listing.visualItemRect(target).center())
                with patch.object(edge, 'mouse_buttons_down', return_value=True):
                    edge.timer.timeout.emit()
                    assert nav._hovered_item is None
                edge.timer.timeout.emit()
                assert nav._hovered_item is target
                assert target.background().color() == nav._get_faded_bg_color(
                    target.foreground().color().name(), hover=True)
                with patch.object(nav, '_update_item_color') as repaint:
                    for _ in range(10):
                        edge.timer.timeout.emit()
                    repaint.assert_not_called()
                cursor.return_value = listing.viewport().mapToGlobal(listing.visualItemRect(selected).center())
                edge.timer.timeout.emit()
                assert nav._hovered_item is selected
                assert target.background().style() == Qt.BrushStyle.NoBrush
                cursor.return_value = nav.title_label.mapToGlobal(nav.title_label.rect().center())
                edge.timer.timeout.emit()
                assert nav._hovered_item is None
                assert listing.currentItem() is selected and selected.background() == original
                assert app.focusWidget() is focus

                # Reactivation can fall between the last inactive poll and
                # a move to the title without Qt ever seeing a viewport enter.
                cursor.return_value = listing.viewport().mapToGlobal(listing.visualItemRect(target).center())
                edge.timer.timeout.emit()
                assert nav._hovered_item is target
                qt.applicationState.return_value = Qt.ApplicationState.ApplicationActive
                nav._sync_floating_visibility(qt.applicationState.return_value)
                cursor.return_value = nav.title_label.mapToGlobal(nav.title_label.rect().center())
                edge.timer.timeout.emit()
                assert nav._hovered_item is None
                assert target.background().style() == Qt.BrushStyle.NoBrush
    finally:
        nav.close()
        nav.deleteLater()


def test_navigator_hover_updates_only_changed_rows(windows, monkeypatch):
    _, (first, second) = windows
    nav = first.nav_panel
    nav._force_refresh()
    top, bottom = (nav._items_by_window[id(w)] for w in (first, second))
    calls = []
    update = nav._update_item_color

    def record(item):
        if item is not None:
            calls.append(item)
        update(item)

    monkeypatch.setattr(nav, "_update_item_color", record)
    nav._on_item_entered(bottom)
    nav._on_item_entered(bottom)
    assert calls == [bottom]
    calls.clear()
    nav._on_item_entered(top)
    assert calls == [bottom, top]
    assert bottom.background().style() == Qt.BrushStyle.NoBrush
    assert top.background().style() != Qt.BrushStyle.NoBrush


@pytest.mark.parametrize("enabled,folded", [(False, True), (True, True), (True, False)])
@pytest.mark.parametrize("exit_key", [Qt.Key.Key_Escape, Qt.Key.Key_Return])
def test_search_windows_restores_sidebar(windows, activate_test_window, enabled, folded, exit_key):
    _, (host, peer) = windows
    MainWindow._set_navigator_dock_mode('embed')
    if not host.explorer_panel_visible:
        host._toggle_explorer_panel()
    MainWindow._set_embed_enabled_all(enabled)
    host.nav_panel.fold_button.setChecked(folded)
    activate_test_window(host)
    nav = host.nav_panel
    original = (host.nav_panel_visible, nav.in_title_slot, nav.search_input.isVisible())
    peer_state = (peer.window_nav_checkbox.isChecked(), peer.nav_panel.fold_button.isChecked())
    nav.search_input.setText("meadow")
    host._search_windows()
    wait_for_keyboard_focus(nav.search_input)
    assert host.window_nav_checkbox.isChecked() == enabled
    assert (peer.window_nav_checkbox.isChecked(), peer.nav_panel.fold_button.isChecked()) == peer_state
    QTest.keyClicks(nav.search_input, "grove")
    host._search_windows()
    nav.search_input.clear()
    nav.window_list.setCurrentItem(nav._items_by_window[id(peer)])
    QTest.keyClick(nav.search_input, exit_key)
    wait_for_activated_terminal(peer.terminal if exit_key == Qt.Key.Key_Return else host.terminal)
    wait_for_search_restoration(nav)
    assert nav.search_input.text() == "meadow"
    assert nav.fold_button.isChecked() == folded
    assert nav.search_input.isVisible() == (enabled and not folded)
    assert (host.nav_panel_visible, nav.in_title_slot, nav.search_input.isVisible()) == original
    assert (peer.window_nav_checkbox.isChecked(), peer.nav_panel.fold_button.isChecked()) == peer_state


@pytest.mark.parametrize("enabled", [False, True])
def test_search_windows_restores_floating(windows, activate_test_window, enabled):
    _, (host, peer) = windows
    MainWindow._set_navigator_dock_mode('float')
    try:
        host.window_nav_checkbox.setChecked(enabled)
        if enabled:
            host._show_floating_navigator()
        activate_test_window(host)
        host._search_windows()
        nav = MainWindow._global_window_navigator
        wait_for_keyboard_focus(nav.search_input)
        assert host._navigator_is_enabled() == enabled
        assert peer.window_nav_checkbox.isChecked() == enabled
        QTest.keyClick(nav.search_input, Qt.Key.Key_Escape)
        wait_for_keyboard_focus(host.terminal)
        assert nav.isVisible() == enabled
        assert host._navigator_is_enabled() == enabled
    finally:
        MainWindow._set_navigator_dock_mode('embed')


def test_search_arrows_wrap_visible_results(windows):
    _, (first, second) = windows
    third = MainWindow()
    try:
        third.show()
        for window, name in zip((first, second, third), ("Grove East", "Marsh", "Grove West")):
            window.setWindowTitle(name)
        nav = first.nav_panel
        nav._compact_mode = False
        nav._sort_mode = "manual"
        nav._persisted_order = [w._workspace_id for w in (first, second, third)]
        nav._force_refresh()
        edit, listing = nav.search_input, nav.window_list
        edit.setText("Grove")
        assert listing.count() == 3 and listing.isRowHidden(1)
        for key, row in [(Qt.Key.Key_Up, 2), (Qt.Key.Key_Down, 0),
                         (Qt.Key.Key_Down, 2), (Qt.Key.Key_Up, 0)]:
            QTest.keyClick(edit, key)
            assert listing.currentRow() == row
        for query, row in [("Marsh", 1), ("unmatched-fern", -1)]:
            edit.setText(query)
            for key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                QTest.keyClick(edit, key)
                assert listing.currentRow() == row
    finally:
        third._force_closing = True
        third.close()
        third.deleteLater()


def test_search_number_beats_numeric_name_and_partial_number(windows, activate_test_window):
    _, (first, second) = windows
    activate_test_window(first)
    first.setWindowTitle("3")
    second.setWindowTitle("Grove")
    nav = first.nav_panel
    nav._compact_mode = False
    nav._force_refresh()
    # Same gaps as a sidebar filtered to one display.
    nav._set_row_label(nav._items_by_window[id(first)], 13, "3", None)
    nav._set_row_label(nav._items_by_window[id(second)], 3, "Grove", None)
    edit, listing = nav.search_input, nav.window_list
    for query, target in [("13", first), ("3", second), ("3 grove", second), (" 3 ", second)]:
        edit.setText(query)
        assert nav._resolve_window(listing.currentItem()) is target
    assert not nav._items_by_window[id(first)].isHidden()
    QTest.keyClick(edit, Qt.Key.Key_Return)
    wait_for_activated_terminal(second.terminal)


def test_search_windows_returns_to_edge_after_mouse_switch(windows, activate_test_window):
    app, (host, peer) = windows
    if not WindowNavigatorPanel.supports_screen_edge_hiding():
        pytest.skip("No screen edge docking")
    MainWindow._set_navigator_dock_mode("float")
    try:
        activate_test_window(host)
        host._show_floating_navigator()
        nav = MainWindow._global_window_navigator
        tab = nav._edge_tab
        tab.auto_hide = True
        screen = host.screen()
        frame = nav.frameGeometry()
        frame.moveRight(screen.availableGeometry().right())
        tab.stow(screen, "right", frame)
        host._search_windows()
        wait_for_keyboard_focus(nav.search_input)
        listing = nav.window_list
        target = listing.visualItemRect(nav._items_by_window[id(peer)]).center()
        QTest.mousePress(listing.viewport(), Qt.MouseButton.LeftButton, pos=target)
        app.processEvents()
        QTest.mouseRelease(listing.viewport(), Qt.MouseButton.LeftButton, pos=target)
        wait_for_activated_terminal(peer.terminal)
        wait_for_search_restoration(nav)
        assert not nav.isVisible() and nav.navigator_visible()
        assert tab.docked_screen is screen and tab.docked_edge == "right"
    finally:
        MainWindow._set_navigator_dock_mode("embed")


def test_shortcut_search_waits_for_activation_and_ignores_duplicate_enter(windows, activate_test_window):
    app, (host, peer) = windows
    MainWindow._set_navigator_dock_mode("embed")
    activate_test_window(host)
    host._search_windows()
    nav = host.nav_panel
    edit = nav.search_input
    wait_for_keyboard_focus(edit)
    peer.setWindowTitle("Iris Garden")
    nav._compact_mode = False
    nav._force_refresh()
    edit.setText("Iris")
    with patch.object(nav, "_activate_window") as activate:
        QTest.keyClick(edit, Qt.Key.Key_Return)
        QTest.keyClick(edit, Qt.Key.Key_Return)
        QTest.qWait(60)
        activate.assert_called_once_with(peer)
        assert edit.text() == "Iris" and nav.search_active
        assert nav._resolve_window(nav.window_list.currentItem()) is peer
        # Expire the activation deadline without delaying other Qt timers.
        with patch("window_navigator.time", wraps=time) as clock:
            clock.monotonic.return_value = nav._pending_search.deadline + 1
            QTest.qWait(100)
        assert nav._pending_search is None and edit.text() == "Iris"
        QTest.keyClick(edit, Qt.Key.Key_Return)
        assert activate.call_count == 2
        edit.setText("Garden")
        app.processEvents()
        assert nav._pending_search is None and nav.search_active
    QTest.keyClick(edit, Qt.Key.Key_Return)
    wait_for_activated_terminal(peer.terminal)
    wait_for_search_restoration(nav)
    assert not edit.text()


@pytest.mark.parametrize("mode", ["embed", "float"])
def test_window_search_composition_precedes_navigation(windows, activate_test_window, mode):
    from PyQt6.QtGui import QInputMethodEvent

    app, (host, peer) = windows
    MainWindow._set_navigator_dock_mode(mode)
    try:
        activate_test_window(host)
        host._search_windows()
        nav = host.nav_panel if mode == "embed" else MainWindow._global_window_navigator
        edit = nav.search_input
        wait_for_keyboard_focus(edit)
        host.setWindowTitle("松林")
        peer.setWindowTitle("竹林")
        nav._compact_mode = False
        nav._force_refresh()
        selected = nav.window_list.currentItem()
        switched = QSignalSpy(nav.window_switch_requested)
        for key in (Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape):
            app.sendEvent(edit, QInputMethodEvent("zhu", []))
            QTest.keyClick(edit, key)
            assert nav.search_active and not switched
            assert nav.window_list.currentItem() is selected
        commit = QInputMethodEvent()
        commit.setCommitString("竹")
        app.sendEvent(edit, commit)
        assert edit.text() == "竹"
        assert nav._resolve_window(nav.window_list.currentItem()) is peer
        QTest.keyClick(edit, Qt.Key.Key_Return)
        wait_for_activated_terminal(peer.terminal)
        assert len(switched) == 1
    finally:
        MainWindow._set_navigator_dock_mode("embed")


def test_search_abbreviations_preserve_literal_matches_and_order(windows):
    _, (first, second) = windows
    # A literal match in the checkout path would outrank an abbreviation.
    first._window_cwd = '/demo/valley'
    second._window_cwd = '/demo/ridge'
    first.setWindowTitle("Sunset Trail - Smart Terminal")
    second.setWindowTitle("silver_summit_trail - Smart Terminal")
    nav = first.nav_panel
    nav._compact_mode = False
    nav._sort_mode = 'manual'
    nav._persisted_order = [first._workspace_id, second._workspace_id]
    nav._force_refresh()
    listing = nav.window_list
    rows = [listing.item(i).text() for i in range(listing.count())]
    for query in ("SST", "smtra", "summit tra"):
        nav.search_input.setText(query)
        assert nav._resolve_window(listing.currentItem()) is second
        assert [listing.item(i).text() for i in range(listing.count())] == rows
        if query == "smtra":
            assert nav._items_by_window[id(first)].isHidden()
    first.setWindowTitle("SST")
    nav._force_refresh()
    nav.search_input.setText("sst")
    assert nav._resolve_window(listing.currentItem()) is first
    assert not nav._items_by_window[id(second)].isHidden()
    first.setWindowTitle("Field 1-2-3")
    nav._force_refresh()
    for query in ("123", "sv", "s/tra", "sstr z"):
        nav.search_input.setText(query)
        assert listing.currentItem() is None


def test_repeated_shortcut_search_switches_keep_terminal_focus(windows, activate_test_window):
    _, (first, second) = windows
    MainWindow._set_navigator_dock_mode("float")
    try:
        activate_test_window(first)
        for _ in range(5):
            for source, target in ((first, second), (second, first)):
                source._search_windows()
                nav = MainWindow._global_window_navigator
                wait_for_keyboard_focus(nav.search_input)
                first.setWindowTitle("Wildflower Ridge - Smart Terminal")
                second.setWindowTitle("Cedar Valley - Smart Terminal")
                nav._compact_mode = False
                nav._force_refresh()
                QTest.keyClicks(nav.search_input, "cdval" if target is second else "wfrid")
                assert nav._resolve_window(nav.window_list.currentItem()) is target
                QTest.keyClick(nav.search_input, Qt.Key.Key_Return)
                wait_for_activated_terminal(target.terminal)
                wait_for_search_restoration(nav)
                assert nav._pending_search is None
                assert_keyboard_reaches(target.terminal)
    finally:
        MainWindow._set_navigator_dock_mode("embed")


@pytest.mark.parametrize("compact", [False, True])
def test_search_ignores_app_suffix_but_matches_real_names(windows, compact):
    _, (host, peer) = windows
    nav = host.nav_panel
    for window, name in [(host, "pine_grove"), (peer, "winter_garden")]:
        window._window_cwd = f"/demo/{name}"
        window.setWindowTitle(f"{name} - Smart Terminal")
    nav._compact_mode = compact
    nav._force_refresh()
    nav.search_input.setText("ter")
    assert nav._items_by_window[id(host)].isHidden()
    assert nav._resolve_window(nav.window_list.currentItem()) is peer
    nav.search_input.setText("smart")
    assert nav.window_list.currentItem() is None


@pytest.mark.parametrize("change", ["edit", "arrow", "reopen", "compose"])
def test_search_change_cancels_delayed_activation(windows, activate_test_window, change):
    from PyQt6.QtGui import QInputMethodEvent

    app, (host, peer) = windows
    MainWindow._set_navigator_dock_mode("embed")
    activate_test_window(host)
    host._search_windows()
    nav = host.nav_panel
    edit = nav.search_input
    wait_for_keyboard_focus(edit)
    host.setWindowTitle("Lagoon North")
    peer.setWindowTitle("Lagoon South")
    nav._compact_mode = False
    nav._force_refresh()
    edit.setText("Lagoon")
    nav.window_list.setCurrentItem(nav._items_by_window[id(peer)])
    request = object()

    def defer(target):
        assert target is peer
        app._navigator_activation_request = request

    with patch.object(nav, "_activate_window", side_effect=defer):
        QTest.keyClick(edit, Qt.Key.Key_Return)
        assert nav._pending_search is not None
        if change == "edit":
            QTest.keyClicks(edit, " N")
        elif change == "arrow":
            QTest.keyClick(edit, Qt.Key.Key_Up)
        elif change == "compose":
            app.sendEvent(edit, QInputMethodEvent("bei", []))
        else:
            host._search_windows()
        assert getattr(app, "_navigator_activation_request", None) is not request
        assert nav._pending_search is None
        QTest.qWait(60)
        assert nav.search_active and edit.hasFocus()


@pytest.mark.skipif(os.environ.get("QT_QPA_PLATFORM") != "cocoa", reason="macOS Dock restore")
def test_search_edit_during_dock_restore_keeps_focus(windows, activate_test_window):
    _, (host, peer) = windows
    MainWindow._set_navigator_dock_mode("embed")
    activate_test_window(peer)
    peer.showMinimized()
    activate_test_window(host)
    host._search_windows()
    nav = host.nav_panel
    edit = nav.search_input
    wait_for_keyboard_focus(edit)
    host.setWindowTitle("Lagoon North")
    peer.setWindowTitle("Lagoon South")
    nav._compact_mode = False
    nav._force_refresh()
    edit.setText("South")
    assert nav._resolve_window(nav.window_list.currentItem()) is peer
    QTest.keyClick(edit, Qt.Key.Key_Return)
    edit.selectAll()
    QTest.keyClicks(edit, "North")
    QTest.qWait(900)
    assert peer.isMinimized()
    assert nav.search_active and edit.text() == "North"
    assert nav._resolve_window(nav.window_list.currentItem()) is host
    wait_for_keyboard_focus(edit)


def test_closed_search_result_preserves_query_and_allows_retry(windows, activate_test_window):
    app, (host, peer) = windows
    MainWindow._set_navigator_dock_mode("embed")
    activate_test_window(host)
    host._search_windows()
    nav = host.nav_panel
    edit = nav.search_input
    wait_for_keyboard_focus(edit)
    host.setWindowTitle("Jade Valley")
    peer.setWindowTitle("Jade River")
    nav._compact_mode = False
    nav._force_refresh()
    edit.setText("Jade River")
    with patch.object(nav, "_activate_window"):
        QTest.keyClick(edit, Qt.Key.Key_Return)
        assert nav._pending_search is not None
        peer._force_closing = True
        peer.close()
        app.processEvents()
        nav._force_refresh()
        # Deferred deletion and activation completion run on separate turns.
        # Require prompt cancellation before the normal 3.2 s deadline.
        for _ in range(100):
            if nav._pending_search is None:
                break
            QTest.qWait(10)
    assert edit.text() == "Jade River" and nav.search_active
    assert nav.window_list.currentItem() is None
    assert nav._pending_search is None
    edit.setText("Jade Valley")
    QTest.keyClick(edit, Qt.Key.Key_Return)
    wait_for_activated_terminal(host.terminal)
    wait_for_search_restoration(nav)


def test_search_rebuild_reselects_best_when_selected_window_closes(windows):
    app, (first, second) = windows
    third = MainWindow()
    try:
        third.show()
        first.setWindowTitle("River Delta")
        second.setWindowTitle("Delta")
        third.setWindowTitle("Delta Trail")
        nav = first.nav_panel
        nav._compact_mode = False
        nav._sort_mode = "manual"
        nav._persisted_order = [w._workspace_id for w in (first, second, third)]
        nav._force_refresh()
        nav.search_input.setText("Delta")
        assert nav._resolve_window(nav.window_list.currentItem()) is second
        nav.window_list.setCurrentItem(nav._items_by_window[id(third)])
        nav._force_refresh()
        assert nav._resolve_window(nav.window_list.currentItem()) is third
        third._force_closing = True
        third.close()
        # Windows can activate the owner before the closed row is removed.
        nav.select_window(first)
        app.processEvents()
        nav._force_refresh()
        assert nav._resolve_window(nav.window_list.currentItem()) is second
        nav.select_window(first)
        assert nav._resolve_window(nav.window_list.currentItem()) is second
        nav.search_input.clear()
        assert nav._resolve_window(nav.window_list.currentItem()) is first
    finally:
        if not sip.isdeleted(third):
            third._force_closing = True
            third.close()
            third.deleteLater()


def test_handle_drag_menu_resume_and_nearby_pointer(windows, activate_test_window, monkeypatch):
    from i18n import t
    from PyQt6.QtGui import QAction

    app, (w, _) = windows
    if not WindowNavigatorPanel.supports_screen_edge_hiding():
        pytest.skip("Compositor controls placement")
    activate_test_window(w)
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'float')
    monkeypatch.setattr(MainWindow, '_global_window_navigator', None)
    w._saved_navigator_enabled = True
    screen = w.screen()
    area = screen.availableGeometry()
    config = {'navigator_geometry': [area.left(), area.top() + 80, 320, 240],
              'navigator_edge_auto_hide': True}
    with patch('app_config.read_config', return_value=config), patch(
            'app_config.update_config', side_effect=lambda data, **kw: config.update(data)), patch(
            'window_navigator.QCursor.pos', return_value=area.center()) as pointer:
        w._restore_navigator_on_startup()
        panel = MainWindow._global_window_navigator
        try:
            tab = panel._edge_tab
            QTest.qWait(100)
            action = QAction()
            action.setCheckable(True)
            w._sync_nav_menu_state(action)
            assert action.isChecked() and not panel.isVisible()
            tab._poll_edge()
            assert tab.hover_timer.interval() == 100
            pointer.return_value = tab.geometry().center() + QPoint(60 if tab.docked_edge == "left" else -60, 0)
            tab._poll_edge()
            assert tab.hover_timer.interval() == 16
            pointer.return_value = area.center()
            tab._poll_edge()
            assert not panel.isVisible()
            target = QPoint(area.right() - 1, area.top() + area.height() * 2 // 3)
            start = tab.rect().center()
            finish = tab.mapFromGlobal(target)
            QTest.mousePress(tab, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(tab, finish)
            assert tab._handle_preview.isVisible()
            preview = tab._handle_preview.geometry()
            assert preview.size() == tab.size()
            QTest.mouseRelease(tab, Qt.MouseButton.LeftButton, pos=finish)
            assert tab.docked_edge == 'right' and not tab._handle_preview.isVisible()
            assert tab.geometry() == preview
            assert abs(tab.geometry().center().y() - target.y()) <= 1
            assert not panel.isVisible()
            saved = tab.geometry()
            tab._last_health -= 30
            tab._check_handle_health()
            assert tab._screen_settle.isActive()
            tab._settle_screen()
            assert tab.geometry() == saved
            QTest.mouseClick(tab, Qt.MouseButton.RightButton, pos=tab.rect().center())
            menu = app.activePopupWidget()
            assert menu is not None
            top = next(a for a in menu.actions() if a.text() == t('window.dock_top'))
            top.trigger()
            menu.close()
            assert tab.docked_edge == 'top'
            panel.reset_handle_position(screen)
            assert tab._highlight.isActive() and tab.docked_edge == 'right'
            tab._handle_menu().actions()[-1].trigger()
            assert panel.isVisible() and not tab.auto_hide
            assert config['navigator_edge_auto_hide'] is False
        finally:
            panel.close()


def test_exposed_transparent_handle_recovers_without_focus_change(windows, activate_test_window):
    app, (w, _) = windows
    if app.platformName() != "cocoa":
        pytest.skip("AppKit window alpha")
    w.showMaximized()
    activate_test_window(w)
    area = w.screen().availableGeometry()
    panel = WindowNavigatorPanel()
    tab = panel._edge_tab
    try:
        with patch('window_navigator.QCursor.pos', return_value=area.center()):
            panel.setGeometry(area.right() - 319, area.center().y() - 120, 320, 240)
            tab.stow(w.screen(), 'right', panel.frameGeometry())
            native = w._native_ns_window(tab)
            QTest.qWait(300)
            focus = app.focusWindow()
            assert tab._inline is None
            for check in (tab._check_handle_health, tab._check_native_visibility):
                native.setAlphaValue_(0.0)
                assert native.isVisible() and tab.windowHandle().isExposed()
                check()
                QTest.qWait(50)
                child = tab._inline
                assert child is not None and child.isVisible() and child.parentWidget() is w
                assert child.mapToGlobal(QPoint()) == tab.geometry().topLeft()
                native.setAlphaValue_(1.0)
                check()
                QTest.qWait(50)
                assert tab._inline is None and app.focusWindow() is focus
            # A stage thumbnail may still be reported as an onscreen window.
            thumbnail = {'kCGWindowIsOnscreen': True, 'kCGWindowAlpha': 1,
                         'kCGWindowBounds': {'X': 0, 'Y': 0, 'Width': 16, 'Height': 32}}
            with patch('Quartz.CGWindowListCopyWindowInfo', return_value=[thumbnail]):
                tab._check_handle_health()
                QTest.qWait(50)
                assert tab._inline is not None and tab._inline.isVisible()
            tab._check_handle_health()
            QTest.qWait(50)
            assert tab._inline is None and app.focusWindow() is focus
    finally:
        panel.close()


def test_startup_recovers_inline_handle_during_native_loss(windows, activate_test_window):
    from PyQt6.QtGui import QEnterEvent

    app, (w, _) = windows
    if app.platformName() != "cocoa":
        pytest.skip("AppKit ordering")
    w.showMaximized()
    activate_test_window(w)
    area = w.screen().availableGeometry()
    panel = WindowNavigatorPanel()
    tab = panel._edge_tab
    try:
        with patch('window_navigator.QCursor.pos', return_value=area.center()) as pointer:
            panel.setGeometry(area.right() - 319, area.center().y() - 120, 320, 240)
            tab.stow(w.screen(), 'right', panel.frameGeometry())
            native = w._native_ns_window(tab)
            QTest.qWait(200)
            focus = app.focusWindow()
            for attempt in range(2):
                assert native.isVisible()
                native.orderOut_(None)
                for _ in range(40):
                    if tab._inline is not None and tab._inline.isVisible():
                        break
                    QTest.qWait(10)
                child = tab._inline
                assert child is not None and child.isVisible() and not native.isVisible()
                assert child.parentWidget() is w and app.focusWindow() is focus
                assert child.mapToGlobal(QPoint()) == tab.geometry().topLeft()
                assert child.size() == tab.size()
                from drag_feedback import NavigatorDrop
                preview = SimpleNamespace(_thumb=None, _details='')
                hit = NavigatorDrop(preview).hit(w, tab.geometry().center(), panel,
                                                 can_detach=True, release=True)
                assert hit == (w, 'nav_detach', panel)
                if attempt == 0:
                    tab._check_native_visibility()
                    for _ in range(50):
                        if tab._inline is None:
                            break
                        QTest.qWait(10)
                    assert tab._inline is None and native.isVisible()
                else:
                    pointer.return_value = tab.geometry().center()
                    point = QPointF(child.mapFromGlobal(pointer.return_value))
                    app.sendEvent(child, QEnterEvent(point, point, QPointF(pointer.return_value)))
                    assert panel.isVisible() and tab._inline is None
                    assert app.focusWindow() is focus
    finally:
        panel.close()


@pytest.mark.parametrize("action", ["move", "reorder", "merge", "missed_release"])
def test_native_list_held_drag_survives_empty_qt_buttons(windows, activate_test_window, action):
    app, (source, target) = windows
    if app.platformName() != 'cocoa':
        pytest.skip('AppKit forwards floating navigator mouse events')
    import objc
    import AppKit
    from AppKit import NSApp, NSEvent
    from window_group_move import move_window_to_point

    nav = WindowNavigatorPanel()
    try:
        nav.show_floating()
        activate_test_window(source)
        nav._force_refresh()
        listing = nav.window_list
        item = nav._items_by_window[id(target)]
        listing.scrollToItem(item)
        view = objc.objc_object(c_void_p=int(nav.winId()))
        origin = listing.viewport().mapTo(nav, listing.visualItemRect(item).center())

        def send(kind, pos):
            point = view.convertPoint_toView_((pos.x(), pos.y()), None)
            event = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
                kind, point, 0, 1, view.window().windowNumber(), None, 1, 1, 1.0)
            NSApp.sendEvent_(event)
            app.processEvents()

        end = QPoint(-80, origin.y())
        moved = QSignalSpy(listing.model().rowsMoved)
        if action == 'move':
            bounds = source.screen().availableGeometry()
            target.setGeometry(bounds.x() + 10, bounds.y() + 40, 740, 480)
            drop = bounds.center() + QPoint(bounds.width() // 5, 0)
            nav.move(bounds.topLeft() + QPoint(10, 50))
            QTest.qWait(60)
            initial = target.geometry()
            end = nav.mapFromGlobal(drop)
        elif action == 'reorder':
            other = listing.visualItemRect(nav._items_by_window[id(source)])
            end = listing.viewport().mapTo(nav, other.center() + QPoint(
                0, other.height() // 4 * (1 if listing.row(item) == 0 else -1)))
        elif action == 'merge':
            drop = source._tab_drop_strip_rect().center()
            nav.move(drop + QPoint(70, 60))
            QTest.qWait(60)
            assert QApplication.topLevelAt(drop) is source
            end = nav.mapFromGlobal(drop)
            page = target.tab_widget.currentWidget()
        with patch.object(AppKit, 'NSEvent', wraps=NSEvent) as events, patch(
                'window_navigator.move_window_to_point', wraps=move_window_to_point) as move:
            events.pressedMouseButtons.return_value = 1
            send(AppKit.NSEventTypeLeftMouseDown, origin)
            send(AppKit.NSEventTypeLeftMouseDragged, origin + QPoint(25, 0))
            send(AppKit.NSEventTypeLeftMouseDragged, end)
            assert listing.is_dragging()
            assert not app.mouseButtons() & Qt.MouseButton.LeftButton
            QTest.qWait(350)
            assert listing.is_dragging()
            if action == 'reorder':
                assert listing._ghost is None
            else:
                assert listing._ghost.isVisible()
            events.pressedMouseButtons.return_value = 0
            if action == 'missed_release':
                QTest.qWait(200)
                assert not listing.is_dragging()
            send(AppKit.NSEventTypeLeftMouseUp, end)
            assert not listing.is_dragging()
            assert listing._ghost is None
            if action == 'move':
                move.assert_called_once_with(target, drop)
                assert target.geometry().topLeft() != initial.topLeft()
            else:
                move.assert_not_called()
            assert len(moved) == int(action == 'reorder')
            if action == 'merge':
                assert source.tab_widget.currentWidget() is page
    finally:
        nav.close()
        nav.deleteLater()


@pytest.mark.parametrize('side', ['right', 'left', 'top', 'bottom'])
def test_drag_to_stowed_handle_detaches_before_and_after_reveal(windows, activate_test_window, side):
    app, (source, other) = windows
    from widgets import TabDragPreview
    from i18n import t
    panel = WindowNavigatorPanel()
    try:
        panel.show_floating()
        if side == 'right':
            source.showMaximized()
        activate_test_window(source)
        edge = panel._edge_tab
        index = source._add_new_tab(tab_name='Garden')
        term = source.tab_terminals[index][0]
        with patch.object(MainWindow, '_global_window_navigator', panel), \
                patch.object(edge, 'mouse_buttons_down', return_value=True):
            actions = ('quick', 'hold', 'merge') if side == 'right' else ('quick', 'hold')
            for action in actions:
                panel._force_refresh()
                edge.stow(source.screen(), side, panel.frameGeometry())
                QTest.qWait(80)
                assert edge.isVisible()
                pos = edge.frameGeometry().center()
                with patch.object(QCursor, 'pos', return_value=pos) as pointer, patch.object(
                        QApplication, 'mouseButtons', return_value=Qt.MouseButton.LeftButton) as buttons:
                    source._begin_tab_drag(index, pos)
                    timer = source._tab_drag_timer
                    timer.timeout.emit()
                    card = next(c for c in app.topLevelWidgets() if isinstance(c, TabDragPreview)
                                and c.cancel_drag is not None)
                    assert t('tab.drag_detach') in card._action
                    assert card._desktop == (source.screen().availableGeometry(), source.geometry())
                    assert not card.frameGeometry().intersects(edge.frameGeometry())
                    if action != 'quick':
                        # Coalesced drag ticks may straddle the 220 ms hover
                        # threshold. Wait for the panel and the next preview update.
                        deadline = time.monotonic() + 2
                        while time.monotonic() < deadline and timer.isActive():
                            if panel.isVisible() and not card.frameGeometry().intersects(panel.frameGeometry()):
                                break
                            QTest.qWait(15)
                        assert panel.isVisible()
                        assert t('tab.drag_detach') in card._action
                        assert not card.frameGeometry().intersects(panel.frameGeometry())
                    if action == 'merge':
                        listing = panel.window_list
                        item = panel._items_by_window[id(other)]
                        listing.scrollToItem(item)
                        view = listing.viewport()
                        pointer.return_value = view.mapToGlobal(listing.visualItemRect(item).intersected(view.rect()).center())
                        timer.timeout.emit()
                        assert panel._hovered_item is item
                        assert t('tab.drop_as_new_tab') in card._action
                    buttons.return_value = Qt.MouseButton.NoButton
                    timer.timeout.emit()
                child = term._owner_window
                if action == 'merge':
                    assert child is other
                else:
                    assert child not in (source, other)
                    QTest.qWait(200)
                    assert child.size() == source.size()
                    assert child.windowOpacity() > 0
                assert child.isVisible()
                app._layout_undo.button.click()
                QTest.qWait(60)
                assert term._owner_window is source
                activate_test_window(source)
    finally:
        source._cancel_layout_drag()
        panel.close()
        panel.deleteLater()


def press_recent_window(widget, key=None, repeat=False):
    if key is None:
        key = Qt.Key.Key_Tab if sys.platform == "darwin" else Qt.Key.Key_QuoteLeft
    if QApplication.platformName() != "cocoa":
        QTest.keyClick(widget, key, Qt.KeyboardModifier.AltModifier)
        return
    import objc
    from AppKit import (NSApp, NSEvent, NSEventModifierFlagOption,
                        NSEventTypeKeyDown, NSEventTypeKeyUp)
    number = objc.objc_object(c_void_p=int(widget.window().winId())).window().windowNumber()
    text, base, code = ("\t", "\t", 48) if key == Qt.Key.Key_Tab else ("·", "`", 50)
    for kind in (NSEventTypeKeyDown, NSEventTypeKeyUp):
        event = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
            kind, (0, 0), NSEventModifierFlagOption, time.monotonic(), number, None,
            text, base, repeat and kind == NSEventTypeKeyDown, code)
        NSApp.postEvent_atStart_(event, False)


def test_recent_window_toggles_by_activation_and_skips_closed(windows, activate_test_window):
    app, (first, second) = windows
    third = MainWindow()
    try:
        third.show()
        for window in (second, first, third):
            activate_test_window(window)
            window.terminal.setFocus()
            wait_for_activated_terminal(window.terminal)

        default = "Alt+Tab" if sys.platform == "darwin" else "Alt+`"

        def switch(source, target):
            action = source.shortcut_actions["recent_window"]
            assert action.shortcut() == QKeySequence(default)
            assert not action.autoRepeat()
            with (patch.object(source.terminal, "_backend", SimpleNamespace(is_running=True)),
                  patch.object(source.terminal, "_write_to_backend") as write):
                press_recent_window(source.terminal)
                wait_for_activated_terminal(target.terminal)
                write.assert_not_called()

        for _ in range(5):
            switch(third, first)
            switch(first, third)
        first._force_closing = True
        first.close()
        app.processEvents()
        switch(third, second)
        third.hide()
        with patch.object(WindowNavigatorPanel, "_activate_window") as activate:
            second.shortcut_actions["recent_window"].trigger()
            activate.assert_not_called()
        assert_keyboard_reaches(second.terminal)
    finally:
        third._force_closing = True
        third.close()
        third.deleteLater()


def test_recent_window_respects_overrides_and_plain_tab(windows, activate_test_window, monkeypatch):
    _, (window, _) = windows
    activate_test_window(window)
    terminal = window.terminal
    terminal.setFocus()
    wait_for_activated_terminal(terminal)
    default = window.shortcut_actions["recent_window"].shortcut().toString()
    monkeypatch.setattr(window, "_custom_shortcuts", {"new_tab": default})
    assert window._shortcut_keys("recent_window", default) == []
    window._custom_shortcuts = {"recent_window": ""}
    assert window._shortcut_keys("recent_window", default) == []
    monkeypatch.setattr(terminal, "_backend", SimpleNamespace(is_running=True))
    monkeypatch.setattr(terminal, "is_starting", lambda: False)
    with patch.object(terminal, "_write_to_backend", return_value=True) as write:
        QTest.keyClick(terminal, Qt.Key.Key_Tab)
        write.assert_called_once_with(b"\t")


def test_recent_window_from_floating_search_restores_minimized(windows, activate_test_window):
    _, (first, second) = windows
    for window in (first, second):
        activate_test_window(window)
        window.terminal.setFocus()
        wait_for_activated_terminal(window.terminal)
    second._open_floating_navigator(wait_for_visit=False)
    nav = MainWindow._global_window_navigator
    try:
        first.showMinimized()
        focus_floating_search(nav, activate_test_window)
        QTest.keyClicks(nav.search_input, "fictional")
        press_recent_window(nav.search_input)
        wait_for_activated_terminal(first.terminal)
        assert not first.isMinimized()
        assert nav.search_input.text() == "fictional"
        press_recent_window(first.terminal)
        wait_for_activated_terminal(second.terminal)
    finally:
        nav.close()


def test_recent_window_rebound_to_option_grave(windows, activate_test_window, monkeypatch):
    app, (first, second) = windows
    for window in (first, second):
        activate_test_window(window)
        window.terminal.setFocus()
        wait_for_activated_terminal(window.terminal)
        monkeypatch.setattr(window, "_custom_shortcuts", {"recent_window": "Alt+`"})
        window.shortcut_actions["recent_window"].setShortcut(QKeySequence("Alt+`"))
        key = QKeySequence("Alt+`").toString(QKeySequence.SequenceFormat.NativeText)
        groups = window._shortcut_cheatsheet_groups()
        assert sum(seq == key for _, rows in groups for seq, _ in rows) == 1
    if app.platformName() == "cocoa":
        press_recent_window(second.terminal, Qt.Key.Key_QuoteLeft, repeat=True)
        QTest.qWait(50)
        assert app.activeWindow() is second
    press_recent_window(second.terminal, Qt.Key.Key_QuoteLeft)
    wait_for_activated_terminal(first.terminal)
