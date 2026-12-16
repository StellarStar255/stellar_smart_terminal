"""Bounded activation work, using simulated events without a desktop or QApplication."""
from types import SimpleNamespace
from unittest.mock import Mock

from PyQt6.QtCore import QPoint, QRect, Qt

import terminal_input
import window_navigator as navigator
from terminal_widget import TerminalWidget


ACTIVE = Qt.ApplicationState.ApplicationActive
INACTIVE = Qt.ApplicationState.ApplicationInactive


class Timer:
    def __init__(self):
        self.pending = False

    def start(self, *args):
        self.pending = True

    def stop(self):
        self.pending = False

    def isActive(self):
        return self.pending


def test_coalesce_repeated_native_activation(monkeypatch):
    app = Mock()
    app.platformName.return_value = 'cocoa'
    app.applicationState.return_value = ACTIVE
    monkeypatch.setattr(navigator, 'QApplication', app)
    monkeypatch.setattr(navigator, 'sip', SimpleNamespace(isdeleted=lambda _: False))
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(navigator, 'time', clock)
    tab = SimpleNamespace(panel=Mock(), timer=Timer(), hover_timer=Timer(),
                          _last_restore=None, _focus_settle=Timer(), _visibility_check=Timer(),
                          _native_recovery_times={'handle': [0.1, 0.2]},
                          docked_screen=None, _handle_recheck=Timer(), _inline=None, _inline_check=Timer(),
                          _waiting_for_input=False, _stop_background_checks=lambda: None)
    tab._queue_inline_check = lambda: navigator._NavigatorEdgeTab._queue_inline_check(tab)
    tab._wait_for_input = lambda: navigator._NavigatorEdgeTab._wait_for_input(tab)
    tab._stop_input_recovery = lambda: navigator._NavigatorEdgeTab._stop_input_recovery(tab)
    tab._application_state_changed = lambda state: navigator._NavigatorEdgeTab._application_state_changed(tab, state)
    for i in range(1000):
        now = i / 60
        tab._application_state_changed(ACTIVE if i % 2 == 0 else INACTIVE)
    sync = tab.panel._sync_floating_visibility
    assert sync.call_count == 2
    assert not tab._inline_check.pending  # No handle while undocked.
    assert tab._focus_settle.pending
    now += 1
    tab._focus_settle.stop()
    navigator._NavigatorEdgeTab._finish_focus_change(tab)
    assert sync.call_count == 3
    sync.assert_called_with(ACTIVE)
    assert not tab._focus_settle.pending
    # A restore that provokes another focus change must not keep retrying.
    tab._application_state_changed(INACTIVE)
    tab._application_state_changed(ACTIVE)
    assert tab._focus_settle.pending
    now += 1
    tab._focus_settle.stop()
    navigator._NavigatorEdgeTab._finish_focus_change(tab)
    assert sync.call_count == 4
    sync.assert_called_with(INACTIVE)
    assert tab._visibility_check.pending
    tab.panel.isMinimized.return_value = False
    tab._visibility_check.stop()
    now += 1
    navigator._NavigatorEdgeTab._check_native_visibility(tab)
    assert sync.call_count == 5
    sync.assert_called_with(ACTIVE)
    # If even this restore generates focus churn, do not start another loop.
    tab._application_state_changed(INACTIVE)
    tab._application_state_changed(ACTIVE)
    now += 1
    tab._focus_settle.stop()
    navigator._NavigatorEdgeTab._finish_focus_change(tab)
    assert sync.call_count == 6
    assert not tab._visibility_check.pending
    assert tab._waiting_for_input
    event = navigator.QEvent(navigator.QEvent.Type.KeyPress)
    assert not navigator._NavigatorEdgeTab.eventFilter(tab, None, event)
    assert not tab._waiting_for_input
    assert not tab._native_recovery_times
    assert tab._visibility_check.pending
    tab._application_state_changed(ACTIVE)
    sync.assert_called_with(ACTIVE)
    assert not tab._restore_retried


def test_hidden_edge_does_not_retry_forever(monkeypatch):
    app = Mock()
    app.applicationState.return_value = ACTIVE
    monkeypatch.setattr(navigator, 'QApplication', app)
    monkeypatch.setattr(navigator, 'QCursor', SimpleNamespace(pos=lambda: QPoint(799, 300)))
    screen = SimpleNamespace(geometry=lambda: QRect(0, 0, 800, 600))
    tab = SimpleNamespace(docked_screen=screen, isVisible=lambda: False, _watch_missing_handle=Mock(),
                          _handle_retries=0, _focus_settle=Timer(), hover_timer=Timer(), _show_at_edge=Mock())
    tab.hover_timer.start()
    tab._focus_settle.start()
    navigator._NavigatorEdgeTab.check_edge_hover(tab)
    tab._show_at_edge.assert_not_called()
    tab._focus_settle.stop()
    for _ in range(1000):
        navigator._NavigatorEdgeTab.check_edge_hover(tab)
    assert tab._show_at_edge.call_count == 2
    assert not tab.hover_timer.pending


class FocusBase:
    def focusInEvent(self, event):
        pass

    def focusOutEvent(self, event):
        pass


class InputProbe(terminal_input.TerminalInputMixin, FocusBase):
    def __init__(self):
        self._ime_focus_timer = Timer()
        self._cleaned_up = False
        self.cursor_timer = Timer()
        self._preedit_string = ''
        self.hasFocus = lambda: True
        self._accepts_process_input = lambda: True
        self.update = self._resume_cursor_if_focused = lambda: None


def test_idle_focus_churn_does_not_reset_native_ime(monkeypatch):
    app = Mock()
    monkeypatch.setattr(terminal_input, 'QApplication', app)
    monkeypatch.setattr(terminal_input, 'sys', SimpleNamespace(platform='darwin'))
    terminal = InputProbe()
    for _ in range(1000):
        terminal.focusInEvent(None)
        terminal.focusOutEvent(None)
    assert not terminal._ime_focus_timer.pending
    app.inputMethod.assert_not_called()
    terminal.focusInEvent(None)
    assert terminal._ime_focus_timer.pending
    terminal._update_focused_ime()
    app.inputMethod().update.assert_called_once_with(Qt.InputMethodQuery.ImCursorRectangle)
    terminal._preedit_string = 'pin'
    terminal.focusOutEvent(None)
    terminal.focusOutEvent(None)
    app.inputMethod().reset.assert_called_once()
    assert not terminal._preedit_string


def test_stale_resume_cannot_restart_inactive_or_closed_terminal():
    terminal = Mock(_cleaned_up=False, _resume_timer=Timer())
    terminal._resume_timer.start(20)
    TerminalWidget.pause_timers(terminal)
    assert not terminal._resume_timer.pending
    terminal.window().isActiveWindow.return_value = False
    TerminalWidget._resume_if_active(terminal)
    terminal.window().isActiveWindow.return_value = True
    terminal._cleaned_up = True
    TerminalWidget._resume_if_active(terminal)
    terminal.resume_timers.assert_not_called()
    terminal._cleaned_up = False
    TerminalWidget._resume_if_active(terminal)
    terminal.resume_timers.assert_called_once()


def test_settle_uses_current_state_and_ignores_disposed_panel(monkeypatch):
    app = Mock()
    app.applicationState.return_value = INACTIVE
    monkeypatch.setattr(navigator, 'QApplication', app)
    panel = Mock()
    tab = SimpleNamespace(panel=panel, _restore_retried=False)
    monkeypatch.setattr(navigator, 'sip', SimpleNamespace(isdeleted=lambda obj: False))
    navigator._NavigatorEdgeTab._finish_focus_change(tab)
    panel._sync_floating_visibility.assert_called_once_with(INACTIVE)
    monkeypatch.setattr(navigator, 'sip', SimpleNamespace(isdeleted=lambda obj: True))
    navigator._NavigatorEdgeTab._finish_focus_change(tab)
    navigator._NavigatorEdgeTab._application_state_changed(tab, ACTIVE)
    assert panel._sync_floating_visibility.call_count == 1


def test_non_cocoa_keeps_immediate_focus_behavior(monkeypatch):
    app = Mock()
    monkeypatch.setattr(navigator, 'QApplication', app)
    monkeypatch.setattr(navigator, 'sip', SimpleNamespace(isdeleted=lambda obj: False))
    monkeypatch.setattr(terminal_input, 'QApplication', app)
    for platform, backend in [('linux', 'xcb'), ('linux', 'wayland'), ('win32', 'windows')]:
        app.platformName.return_value = backend
        monkeypatch.setattr(terminal_input, 'sys', SimpleNamespace(platform=platform))
        tab = SimpleNamespace(panel=Mock())
        navigator._NavigatorEdgeTab._application_state_changed(tab, ACTIVE)
        tab.panel._sync_floating_visibility.assert_called_once_with(ACTIVE)
        terminal = InputProbe()
        terminal.focusInEvent(None)
        terminal.focusOutEvent(None)
        assert not terminal._ime_focus_timer.pending
    assert app.inputMethod().reset.call_count == app.inputMethod().update.call_count == 3


def test_late_input_method_timer_skips_stale_focus(monkeypatch):
    app = Mock()
    monkeypatch.setattr(terminal_input, 'QApplication', app)
    terminal = InputProbe()
    terminal.hasFocus = lambda: False
    terminal._update_focused_ime()
    terminal.hasFocus = lambda: True
    terminal._cleaned_up = True
    terminal._update_focused_ime()
    app.inputMethod.assert_not_called()


def test_brief_visibility_does_not_rearm_edge_retries(monkeypatch):
    app = Mock()
    app.applicationState.return_value = ACTIVE
    monkeypatch.setattr(navigator, 'QApplication', app)
    monkeypatch.setattr(navigator, 'QCursor', Mock())
    monkeypatch.setattr(navigator, 'time', SimpleNamespace(monotonic=lambda: now))
    screen = Mock()
    screen.geometry().contains.return_value = False
    tab = SimpleNamespace(docked_screen=screen, _last_pointer=None, _watch_missing_handle=Mock(),
                          _handle_retries=0, _handle_visible_since=None, _focus_settle=Timer(),
                          hover_timer=Timer(), _show_at_edge=Mock(),
                          _sync_hover_timer=Mock(), isVisible=lambda: visible)
    tab.hover_timer.start()
    for i in range(1000):
        if not tab.hover_timer.pending:
            break
        now, visible = i * .016, bool(i % 2)
        navigator._NavigatorEdgeTab.check_edge_hover(tab)
    assert tab._show_at_edge.call_count == 2
    assert not tab.hover_timer.pending


def test_show_does_not_raise_after_loss_of_activation(monkeypatch):
    app = Mock()
    app.platformName.return_value = 'xcb'
    app.applicationState.return_value = ACTIVE
    monkeypatch.setattr(navigator, 'QApplication', app)
    widget = Mock()
    widget.show.side_effect = lambda: setattr(app.applicationState, 'return_value', INACTIVE)
    navigator._NavigatorEdgeTab._show_at_edge(SimpleNamespace(_focus_settle=Timer()), widget)
    widget.show.assert_called_once()
    widget.raise_.assert_not_called()


def test_screen_change_cannot_restart_background_work_during_focus_burst(monkeypatch):
    app = Mock()
    app.platformName.return_value = 'cocoa'
    app.screens.return_value = [object(), object()]
    monkeypatch.setattr(navigator, 'QApplication', app)
    monkeypatch.setattr(navigator, 'QWidget', Mock())
    tab = Mock()
    tab._focus_settle.isActive.return_value = True
    tab._background_timer.isActive.return_value = False
    navigator._NavigatorEdgeTab.sync_background_visibility(tab, INACTIVE)
    tab._start_background_checks.assert_not_called()
    tab._can_show_in_background.assert_not_called()
    navigator.QWidget.setVisible.assert_not_called()


def test_activation_during_show_cannot_restart_polling(monkeypatch):
    app = Mock()
    app.platformName.return_value = 'xcb'
    app.applicationState.return_value = ACTIVE
    monkeypatch.setattr(navigator, 'QApplication', app)
    monkeypatch.setattr(navigator, 'sip', SimpleNamespace(isdeleted=lambda obj: False))
    widget = Mock()
    tab = SimpleNamespace(_focus_settle=Timer(), docked_screen=object(), hover_timer=Timer())
    widget.show.side_effect = tab._focus_settle.start
    navigator._NavigatorEdgeTab._show_at_edge(tab, widget)
    navigator._NavigatorEdgeTab._sync_hover_timer(tab)
    widget.raise_.assert_not_called()
    assert not tab.hover_timer.pending
    tab._focus_settle.stop()
    widget.show.side_effect = None
    navigator._NavigatorEdgeTab._show_at_edge(tab, widget)
    widget.raise_.assert_called_once()


def test_stable_edge_can_recover_after_another_hide(monkeypatch):
    app = Mock()
    app.applicationState.return_value = ACTIVE
    monkeypatch.setattr(navigator, 'QApplication', app)
    monkeypatch.setattr(navigator, 'QCursor', Mock())
    monkeypatch.setattr(navigator, 'time', SimpleNamespace(monotonic=lambda: now))
    screen = Mock()
    screen.geometry().contains.return_value = False
    tab = SimpleNamespace(docked_screen=screen, _last_pointer=None, _focus_settle=Timer(),
                          _handle_retries=2, _handle_visible_since=None, hover_timer=Timer(),
                          _show_at_edge=Mock(), isVisible=lambda: visible)
    visible = True
    for now in (0, .1, .49):
        navigator._NavigatorEdgeTab.check_edge_hover(tab)
        assert tab._handle_retries == 2
    now = .51
    navigator._NavigatorEdgeTab.check_edge_hover(tab)
    visible = False
    navigator._NavigatorEdgeTab.check_edge_hover(tab)
    tab._show_at_edge.assert_called_once_with(tab)


def test_restored_zoom_follows_changed_dock_inset_without_toggling():
    window = Mock()
    window.isMaximized.return_value = True
    window.isMinimized.return_value = False
    native = window._native_ns_window.return_value
    native.isZoomed.return_value = native.isVisible.return_value = True
    native.inLiveResize.return_value = native.isMiniaturized.return_value = False
    area = QRect(0, 80, 1280, 696)
    native.screen.return_value.visibleFrame.return_value = area
    for delta in (-3, 2):
        native.frame.return_value = area.adjusted(0, 0, 0, delta)
        navigator._fit_restored_zoom(window)
        native.setFrame_display_.assert_called_once_with(area, True)
        native.setFrame_display_.reset_mock()
    native.frame.return_value = area
    navigator._fit_restored_zoom(window)
    native.frame.return_value = area.adjusted(0, 0, 0, -3)
    native.inLiveResize.return_value = True
    navigator._fit_restored_zoom(window)
    native.inLiveResize.return_value = False
    window.isMaximized.return_value = False
    navigator._fit_restored_zoom(window)
    native.setFrame_display_.assert_not_called()
    native.zoom_.assert_not_called()
