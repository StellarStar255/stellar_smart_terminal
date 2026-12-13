"""Bounded activation work, using simulated events without a desktop or QApplication."""
from types import SimpleNamespace
from unittest.mock import Mock

from PyQt6.QtCore import Qt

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
                          _last_restore=None, _focus_settle=Timer(),
                          _stop_background_checks=lambda: None)
    tab._application_state_changed = lambda state: navigator._NavigatorEdgeTab._application_state_changed(tab, state)
    for i in range(1000):
        now = i / 60
        tab._application_state_changed(ACTIVE if i % 2 == 0 else INACTIVE)
    sync = tab.panel._sync_floating_visibility
    assert sync.call_count == 2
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
    tab._application_state_changed(ACTIVE)
    sync.assert_called_with(ACTIVE)
    assert not tab._restore_retried


def test_hidden_edge_does_not_retry_forever(monkeypatch):
    app = Mock()
    app.applicationState.return_value = ACTIVE
    monkeypatch.setattr(navigator, 'QApplication', app)
    monkeypatch.setattr(navigator, 'QCursor', Mock())
    tab = SimpleNamespace(docked_screen=object(), isVisible=lambda: False,
                          _handle_retries=0, hover_timer=Timer(), _show_at_edge=Mock())
    tab.hover_timer.start()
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
