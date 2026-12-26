import os
from unittest.mock import Mock

import pytest
from PyQt6.QtCore import QEvent, QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QPushButton

from i18n import t
import pointer_diagnostics as ui
import pointer_native as native


COVER = native.Cover(987654, 89, 'Atlas & Maps', True)


def row(number=89, pid=COVER.pid, layer=3, name=COVER.name):
    return dict(kCGWindowNumber=number, kCGWindowLayer=layer, kCGWindowOwnerPID=pid,
                kCGWindowOwnerName=name, kCGWindowBounds=dict(X=-800, Y=-100, Width=800, Height=700))


def test_window_order_and_displays():
    hit = QPoint(-10, -70)
    target = row(12, os.getpid(), 0)
    for _ in range(100):
        rows = [row(23, 3, 20, 'Dock'), row(), target]
        assert native._mac_cover(rows, 12, hit).name == COVER.name
        assert native._mac_cover(rows, 12, QPoint(900, 70)) is None
        assert native._mac_cover([target, row()], 12, hit) is None
        assert native._mac_cover([row()], 12, hit) is None
        for first in (row(20, os.getpid()), row(21, layer=0)):
            assert native._mac_cover([first, row(), target], 12, hit) is None
        for first in (row(layer=100), row(name='Window Server'), dict(row(), kCGWindowAlpha=0)):
            assert native._mac_cover([first, target], 12, hit) is None


@pytest.fixture(scope='session')
def pointer_app():
    # Keep the native application alive across window teardown. Recreating
    # QApplication per test leaves Cocoa active with Qt reporting inactive.
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(tmp_path, monkeypatch, pointer_app):
    import app_config
    from main_window import MainWindow
    app = pointer_app
    monkeypatch.setattr(app_config, 'get_config_path', lambda: tmp_path / 'config.json')
    win = MainWindow()
    win.show()
    win.activateWindow()
    app.processEvents()
    yield win
    win._force_closing = True
    win.close()
    win.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def test_keyboard_and_permissions(window, monkeypatch, activate_test_window):
    activate_test_window(window)
    action = window.shortcut_actions['check_pointer']
    assert action in window._help_menu.actions()
    key = action.shortcut()
    assert not key.isEmpty()
    monkeypatch.setattr(window, '_custom_shortcuts', {'new_tab': key.toString()})
    assert not window._shortcut_keys('check_pointer', key.toString())
    monkeypatch.setattr(native, 'probe', Mock(side_effect=PermissionError))
    window.terminal.setFocus()
    QTest.keySequence(window.terminal, key)
    dialog = window.findChild(QDialog, 'pointerCheck')
    assert dialog.isVisible()
    assert t('pointer.unavailable') in dialog.findChild(QLabel).text()
    assert len(dialog.findChildren(QPushButton)) == 2
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.isVisible()


def test_monitor_only_repeated_misses(window, monkeypatch):
    app = QApplication.instance()
    monitor = ui.PointerMonitor(app, type(window))
    monitor.timer.stop()
    monkeypatch.setattr(QApplication, 'activeWindow', lambda *_: window)
    monkeypatch.setattr(ui.QCursor, 'pos', lambda: window.mapToGlobal(QPoint(30, 40)))
    sample = Mock(side_effect=range(500))
    monkeypatch.setattr(native, 'press_count', sample)
    probe = Mock(return_value=(COVER, None))
    monkeypatch.setattr(native, 'probe', probe)
    window.statusbar.clearMessage()
    for _ in range(100):
        assert not monitor.eventFilter(window, QEvent(QEvent.Type.MouseButtonPress))
        monitor.tick()
    probe.assert_not_called()
    monitor.tick()
    monitor.tick()
    assert not window.statusbar.currentMessage()
    monitor.state_changed(Qt.ApplicationState.ApplicationInactive)
    assert not monitor.timer.isActive()
    assert monitor.pending is None
    monitor.tick()
    monitor.tick()
    monitor.tick()
    assert not window.statusbar.currentMessage()
    monitor.tick()
    assert COVER.name in window.statusbar.currentMessage()
    button = window.statusbar.findChild(QPushButton, 'pointerNotice')
    assert t('pointer.title') in button.text()
    assert button.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert not window.findChild(QDialog, 'pointerCheck')
    for _ in range(100):
        monitor.tick()
    assert probe.call_count == 5
    monitor.deleteLater()


def test_recovery_respects_buttons_and_modal(window, monkeypatch):
    monkeypatch.setattr(QApplication, 'activeWindow', lambda *_: window)
    bar = window.detachable_tab_bar
    bar._drag_start_pos = QPoint(1, 2)
    term = window.terminal
    term._is_selecting = True
    with monkeypatch.context() as m:
        m.setattr(QApplication, 'mouseButtons', lambda *_: Qt.MouseButton.LeftButton)
        assert ui.recover(window) == 'pointer.busy'
    with monkeypatch.context() as m:
        m.setattr(QApplication, 'activeModalWidget', lambda *_: window)
        assert ui.recover(window) == 'pointer.prompt'
    assert term._is_selecting and bar._drag_start_pos
    assert ui.recover(window) == 'pointer.restored'
    assert not term._is_selecting and bar._drag_start_pos is None


def test_only_explicit_action_can_hide(window, monkeypatch):
    point = window.mapToGlobal(QPoint(50, 50))
    hide = Mock(return_value=True)
    monkeypatch.setattr(native, 'probe', Mock(return_value=(COVER, point)))
    monkeypatch.setattr(native, 'hide_cover', hide)
    monkeypatch.setattr(native, 'hidden', Mock(return_value=False))
    window._check_pointer()
    dialog = window.findChild(QDialog, 'pointerCheck')
    buttons = dialog.findChildren(QPushButton)
    assert buttons[0].isDefault()
    assert COVER.name in dialog.findChild(QLabel).text()
    hide.assert_not_called()
    buttons[2].click()
    for _ in range(150):
        if window.statusbar.currentMessage() == t('pointer.failed'):
            break
        QTest.qWait(20)
    hide.assert_called_once_with(window, point, COVER)
    assert window.statusbar.currentMessage() == t('pointer.failed')


def test_changed_or_own_window_not_hidden(window, monkeypatch):
    point = window.mapToGlobal(QPoint(50, 50))
    monkeypatch.setattr(native.QGuiApplication, 'platformName', lambda: 'cocoa')
    for pid, number in [(COVER.pid, 11), (21, COVER.window), (os.getpid(), COVER.window)]:
        other = native.Cover(pid, number, COVER.name, True)
        monkeypatch.setattr(native, 'probe', Mock(return_value=(other, point)))
        assert not native.hide_cover(window, point, COVER)
    assert not native.hide_cover(window, point, native.Cover(os.getpid(), 22, 'Library', True))


def test_sampled_press_and_window_changes(window, monkeypatch):
    from main_window import MainWindow
    app = QApplication.instance()
    other = MainWindow()
    other.show()
    app.processEvents()
    active = [window]
    monitor = ui.PointerMonitor(app, MainWindow)
    monitor.timer.stop()
    monkeypatch.setattr(QApplication, 'activeWindow', lambda *_: active[0])
    monkeypatch.setattr(ui.QCursor, 'pos', lambda: active[0].mapToGlobal(QPoint(50, 50)))
    probe = Mock(return_value=(COVER, None))
    monkeypatch.setattr(native, 'probe', probe)
    monkeypatch.setattr(native, 'press_count', Mock(side_effect=[False, True, True, False, True,
                                                               False, True, False, True, False, True]))
    try:
        for _ in range(5):
            monitor.tick()
        assert probe.call_count == 2
        active[0] = other
        for _ in range(4):
            monitor.tick()
        assert not other.statusbar.findChild(QPushButton, 'pointerNotice')
        monitor.tick()
        monitor.tick()
        assert other.statusbar.findChild(QPushButton, 'pointerNotice')
        assert not window.statusbar.findChild(QPushButton, 'pointerNotice')
    finally:
        monitor.deleteLater()
        other._force_closing = True
        other.close()
        other.deleteLater()


def test_ignore_unsupported_and_held_drag(window, monkeypatch):
    app = QApplication.instance()
    monitor = ui.PointerMonitor(app, type(window))
    monitor.timer.stop()
    monkeypatch.setattr(QApplication, 'activeWindow', lambda *_: window)
    sample = Mock(side_effect=PermissionError)
    monkeypatch.setattr(native, 'press_count', sample)
    with monkeypatch.context() as m:
        m.setattr(app, '_active_layout_drag', {'owner': window}, raising=False)
        monitor.tick()
        sample.assert_not_called()
    for _ in range(12):
        monitor.tick()
    sample.assert_called_once()
    assert not window.statusbar.findChild(QPushButton, 'pointerNotice')
    monitor.deleteLater()


def test_windows_topmost_and_mouse_transparent_windows(window, monkeypatch):
    import ctypes
    from ctypes import wintypes
    user, kernel = Mock(), Mock()
    user.WindowFromPoint.return_value = COVER.window
    user.GetAncestor.return_value = COVER.window
    kernel.OpenProcess.return_value = 0

    def set_pid(hwnd, out):
        ctypes.cast(out, ctypes.POINTER(wintypes.DWORD))[0] = COVER.pid
        return 1

    user.GetWindowThreadProcessId.side_effect = set_pid
    monkeypatch.setattr(ctypes, 'WinDLL', lambda name: user if name == 'user32' else kernel, raising=False)
    monkeypatch.setattr(native, '_native_point', lambda point: point)
    point = QPoint(-10, 70)
    for flags in (0, 0x28):
        user.GetWindowLongW.return_value = flags
        assert native._windows([point]) == (None, None)
    user.GetWindowLongW.side_effect = [8, 0x20000]
    result, hit = native._windows([point])
    assert result.can_hide and result.pid == COVER.pid and hit == point
    user.ShowWindowAsync.assert_not_called()


def test_x11_minimize_revalidates_client(monkeypatch):
    from types import SimpleNamespace
    import sys
    d, root, frame, client = Mock(), Mock(), Mock(), Mock()
    x = SimpleNamespace(SubstructureRedirectMask=1, SubstructureNotifyMask=2)
    event = Mock()
    lib = SimpleNamespace(X=x, Xatom=Mock(), display=Mock(), protocol=SimpleNamespace(event=event))
    monkeypatch.setitem(sys.modules, 'Xlib', lib)
    monkeypatch.setitem(sys.modules, 'Xlib.Xutil', SimpleNamespace(IconicState=3))
    monkeypatch.setattr(native, '_native_point', lambda point: point)
    lib.display.Display.return_value = d
    d.screen.return_value.root = root
    d.intern_atom.side_effect = lambda name: name
    root.translate_coords.return_value.child = frame
    frame.get_full_property.return_value = None
    frame.translate_coords.return_value.child = client
    client.id = COVER.window
    client.get_wm_class.return_value = ('atlas', COVER.name)
    props = {'_NET_WM_PID': [COVER.pid], '_NET_WM_STATE': ['_NET_WM_STATE_ABOVE'],
             '_NET_WM_WINDOW_TYPE': ['_NET_WM_WINDOW_TYPE_NORMAL']}
    client.get_full_property.side_effect = lambda atom, kind: SimpleNamespace(value=props[atom])
    point = QPoint(-30, 50)
    assert native._x11([point]) == (COVER, point)
    root.send_event.assert_not_called()
    native._x11([point], minimize=COVER)
    root.send_event.assert_called_once()
    props['_NET_WM_PID'] = [os.getpid()]
    assert native._x11([point], minimize=COVER) == (None, None)
    root.send_event.assert_called_once()


def test_click_through_and_stacked_mac_windows():
    point = QPoint(-10, 200)
    target = row(12, os.getpid(), 0)
    rows = [row(90, 135, 8), row(), target]
    assert native._mac_cover(rows, 12, point, hit=12) is None
    assert native._mac_cover(rows, 12, point, hit=89).pid == COVER.pid
    assert native._mac_cover(rows, 12, point, hit=90).pid == 135
    assert native._mac_cover(rows, 12, point, hit=51) is None


@pytest.fixture
def observer(window, monkeypatch):
    app = QApplication.instance()
    monitor = ui.PointerMonitor(app, type(window))
    monkeypatch.setattr(app, '_ignored_pointer_apps', set(), raising=False)
    monkeypatch.setattr(QApplication, 'activeWindow', lambda *_: window)
    point = window.mapToGlobal(QPoint(50, 50))
    monkeypatch.setattr(ui.QCursor, 'pos', lambda: point)
    monkeypatch.setattr(native, 'probe', Mock(return_value=(COVER, point)))
    monitor.state_changed(Qt.ApplicationState.ApplicationActive)
    yield monitor
    monitor.timer.stop()
    monitor.deleteLater()


def test_idle_burst_and_cooldown(observer, window, monkeypatch):
    counter = Mock(return_value=8)
    monkeypatch.setattr(native, 'press_count', counter)
    for _ in range(1000):
        observer.tick()
    assert observer.timer.interval() == 1500
    native.probe.assert_not_called()
    counter.return_value += 3
    observer.tick()
    assert window.findChild(QPushButton, 'pointerNotice')
    assert observer.timer.interval() == 500
    for _ in range(100):
        observer.tick()
    assert counter.call_count == 1001
    assert observer.timer.interval() > 60000


@pytest.mark.parametrize('changed', [True, False])
def test_activation_rechecks_missed_press_only_on_return(observer, window, monkeypatch, changed):
    monkeypatch.setattr(native, 'press_count', Mock(side_effect=[10, 13]))
    observer.tick()
    observer.state_changed(Qt.ApplicationState.ApplicationInactive)
    assert not observer.timer.isActive()
    assert not window.findChild(QPushButton, 'pointerNotice')
    if changed:
        native.probe.return_value = (None, None)
    observer.state_changed(Qt.ApplicationState.ApplicationActive)
    observer._resume()
    assert bool(window.findChild(QPushButton, 'pointerNotice')) != changed
    assert native.press_count.call_count == 2


def test_ignore_applies_to_automatic_checks_only(observer, window, monkeypatch):
    window._check_pointer()
    dialog = window.findChild(QDialog, 'pointerCheck')
    dialog.findChildren(QPushButton)[-1].click()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    monkeypatch.setattr(native, 'press_count', Mock(side_effect=[2, 8]))
    observer.tick()
    observer.tick()
    assert not window.findChild(QPushButton, 'pointerNotice')
    assert (COVER.pid, COVER.name) in ui._ignored()
    window._check_pointer()
    assert COVER.name in window.findChild(QDialog, 'pointerCheck').findChild(QLabel).text()


def test_next_cover_needs_new_confirmation(window, monkeypatch):
    first = window.mapToGlobal(QPoint(50, 50))
    other = native.Cover(987655, 92, 'Sketch', True)
    monkeypatch.setattr(native, 'probe', Mock(return_value=(COVER, first)))
    monkeypatch.setattr(native, 'hidden', Mock(return_value=True))
    monkeypatch.setattr(native, 'hide_cover', Mock(return_value=True))
    window._check_pointer()
    window.findChild(QDialog, 'pointerCheck').findChildren(QPushButton)[2].click()
    native.probe.return_value = (other, first)
    QTest.qWait(850)
    native.hide_cover.assert_called_once_with(window, first, COVER)
    assert other.name in window.statusbar.currentMessage()
    assert window.findChild(QPushButton, 'pointerNotice').source == (other.pid, other.name)


def test_notice_moves_away_from_blocked_corner(window, monkeypatch):
    midpoint = window.width() // 2

    def probe(owner, points):
        for point in points:
            if owner.mapFromGlobal(point).x() > midpoint:
                return COVER, point
        return None, None

    monkeypatch.setattr(native, 'probe', probe)
    monkeypatch.setattr(type(window), 'isActiveWindow', lambda self: True)
    ui._notice(window, COVER, window.mapToGlobal(window.rect().topRight()))
    QTest.qWait(60)
    button = window.findChild(QPushButton, 'pointerNotice')
    assert button.isVisible()
    assert button.mapTo(window, button.rect().topRight()).x() < midpoint
    assert button.focusPolicy() == Qt.FocusPolicy.NoFocus


def test_focus_does_not_follow_moved_or_closed_pane(window):
    target = window.terminal
    target.setFocus()
    window._add_new_tab()
    current = window.terminal
    current.setFocus()
    ui._restore_focus(window, target)
    assert window.terminal is current
    window._close_tab(0)
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    ui._restore_focus(window, target)
    assert window.terminal is current


def test_one_intentional_switch_is_not_a_warning(observer, window, monkeypatch):
    monkeypatch.setattr(native, 'press_count', Mock(side_effect=[10, 11, 100, 102]))
    observer.tick()
    observer.state_changed(Qt.ApplicationState.ApplicationInactive)
    observer.state_changed(Qt.ApplicationState.ApplicationActive)
    observer._resume()
    assert not window.findChild(QPushButton, 'pointerNotice')
    observer.tick()  # New baseline excludes background clicks.
    assert not window.findChild(QPushButton, 'pointerNotice')
    observer.tick()
    assert window.findChild(QPushButton, 'pointerNotice')


def test_focus_recovery_never_activates_a_background_app(window, monkeypatch):
    activate = Mock()
    target = window.terminal
    monkeypatch.setattr(window, 'activateWindow', activate)
    monkeypatch.setattr(window, 'isActiveWindow', lambda: False)
    monkeypatch.setattr(QApplication, 'focusWidget', lambda: None)
    monkeypatch.setattr(QApplication, 'activeWindow', lambda: None)
    monkeypatch.setattr(QApplication, 'applicationState', lambda: Qt.ApplicationState.ApplicationInactive)
    ui._restore_focus(window, target)
    activate.assert_not_called()
    monkeypatch.setattr(QApplication, 'applicationState', lambda: Qt.ApplicationState.ApplicationActive)
    ui._restore_focus(window, target)
    activate.assert_called_once()


def test_retry_preserves_small_overlay_after_cursor_moves(window, monkeypatch, activate_test_window):
    point = window.mapToGlobal(QPoint(21, 24))
    monkeypatch.setattr(ui.QCursor, 'pos', lambda: window.mapToGlobal(window.rect().center()))
    monkeypatch.setattr(native, 'probe', lambda owner, points:
                        (COVER, point) if point in points else (None, None))
    ui._notice(window, COVER, point)
    window._check_pointer()
    dialog = window.findChild(QDialog, 'pointerCheck')
    assert COVER.name in dialog.findChild(QLabel).text()
    activate_test_window(dialog)
    dialog.findChildren(QPushButton)[1].click()
    if QApplication.platformName() == "offscreen":
        activate_test_window(window)
    QTest.qWait(250)
    retry = window.findChild(QDialog, 'pointerCheck')
    assert retry and retry.isVisible()
    assert COVER.name in retry.findChild(QLabel).text()


@pytest.mark.parametrize('action', ['retry', 'hide'])
def test_pending_actions_stop_when_owner_hidden(window, monkeypatch, action):
    point = window.mapToGlobal(QPoint(30, 20))
    monkeypatch.setattr(native, 'probe', Mock(return_value=(COVER, point)))
    monkeypatch.setattr(native, 'hide_cover', Mock(return_value=True))
    window._check_pointer()
    dialog = window.findChild(QDialog, 'pointerCheck')
    dialog.findChildren(QPushButton)[1 if action == 'retry' else 2].click()
    window.hide()
    QTest.qWait(300)
    native.hide_cover.assert_not_called()
    assert not any(d.isVisible() for d in window.findChildren(QDialog, 'pointerCheck'))


def test_only_three_misses_inside_six_seconds_trigger(observer, window):
    point = window.mapToGlobal(QPoint(21, 25))
    for now in (0, 5, 10):
        observer._record(window, point, COVER, 1, now)
    assert not window.findChild(QPushButton, 'pointerNotice')
    observer._record(window, point, COVER, 1, 10.5)
    assert window.findChild(QPushButton, 'pointerNotice')


def test_immediate_reopen_has_one_dialog(window, monkeypatch):
    monkeypatch.setattr(native, 'probe', Mock(return_value=(None, None)))
    for _ in range(8):
        window._check_pointer()
        current = [d for d in window.findChildren(QDialog, 'pointerCheck') if d.isVisible()]
        assert len(current) == 1
        window._check_pointer()
        assert sum(d.isVisible() for d in window.findChildren(QDialog, 'pointerCheck')) == 1
        current[0].reject()


@pytest.mark.parametrize('action', ['retry', 'hide'])
def test_new_check_supersedes_pending_action(window, monkeypatch, action):
    point = window.mapToGlobal(QPoint(30, 20))
    monkeypatch.setattr(native, 'probe', Mock(return_value=(COVER, point)))
    monkeypatch.setattr(native, 'hide_cover', Mock(return_value=True))
    window._check_pointer()
    window.findChild(QDialog, 'pointerCheck').findChildren(QPushButton)[1 if action == 'retry' else 2].click()
    window._check_pointer()
    dialog = window.findChild(QDialog, 'pointerCheck')
    dialog.reject()
    monkeypatch.setattr(QApplication, 'applicationState', lambda: Qt.ApplicationState.ApplicationActive)
    QTest.qWait(300)
    native.hide_cover.assert_not_called()
    assert not window.findChild(QDialog, 'pointerCheck')


def test_retry_does_not_steal_focus_on_deactivation(window, monkeypatch):
    monkeypatch.setattr(native, 'probe', Mock(return_value=(None, None)))
    window._check_pointer()
    window.findChild(QDialog, 'pointerCheck').findChildren(QPushButton)[1].click()
    monkeypatch.setattr(QApplication, 'applicationState', lambda: Qt.ApplicationState.ApplicationInactive)
    QTest.qWait(250)
    native.probe.assert_called_once()
    assert not window.findChild(QDialog, 'pointerCheck')


def test_slow_clicks_are_not_combined_across_deactivation(observer, window, monkeypatch):
    clock = Mock(return_value=0)
    monkeypatch.setattr(ui, 'time', Mock(monotonic=clock))
    monkeypatch.setattr(native, 'press_count', Mock(side_effect=[10, 11, 12, 13]))
    observer.tick()
    observer.tick()
    clock.return_value = 5
    observer.tick()
    clock.return_value = 10
    observer.state_changed(Qt.ApplicationState.ApplicationInactive)
    observer.state_changed(Qt.ApplicationState.ApplicationActive)
    observer._resume()
    assert not window.findChild(QPushButton, 'pointerNotice')


def test_many_mixed_bursts_match_rolling_window(observer, window, monkeypatch):
    import random

    randomizer = random.Random(31415)
    point = window.mapToGlobal(QPoint(21, 25))
    alerts = []
    monkeypatch.setattr(ui, '_notice', lambda owner, cover, point: alerts.append(cover))
    other = native.Cover(987655, 92, 'Sketch', True)
    last = None
    recent = []
    now = 0
    for _ in range(10000):
        now += randomizer.choice([0.1, 1, 5, 6, 7])
        cover = randomizer.choice([COVER, COVER, other, None])
        presses = randomizer.choice([1, 1, 2, 3])
        if last != cover or not cover:
            recent.clear()
        last = cover
        if cover:
            recent.extend([now] * presses)
        observer._record(window, point, cover, presses, now)
        if len(recent) >= 3 and now - recent[-3] <= 6:
            assert alerts == [cover]
            alerts.clear()
            recent.clear()
            now += 91
        else:
            assert not alerts
