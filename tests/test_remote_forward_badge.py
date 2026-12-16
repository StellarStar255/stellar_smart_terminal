"""远程主机列表要标出「这台主机上正挂着端口转发」。

转发挂在 ssh 主连接（control socket）上，进程级；登记也按进程共享，
多窗口的主机列表都能看到。主连接的 socket 没了 → 转发必然没了 → 标记
自动消失、登记清掉。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_remote_forward_badge.py -v
"""
import os
import sys
import unittest
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication  # noqa: E402

import ssh_control  # noqa: E402
from ssh_session import HostConfig  # noqa: E402

_RULE = {"type": "L", "bind_host": "127.0.0.1", "bind_port": "8080",
         "dest_host": "127.0.0.1", "dest_port": "80"}


@pytest.fixture(autouse=True)
def control_master_backend(monkeypatch):
    import independent_forward
    monkeypatch.setattr(independent_forward, 'is_supported', lambda: False)


def test_forwarding_can_move_between_settings_and_toolbar(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from PyQt6.QtWidgets import QMenu
    import app_config
    from i18n import t
    from remote_explorer_widget import RemoteExplorerPanel

    monkeypatch.setenv('STELLAR_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(ssh_control, 'is_supported', lambda: True)
    app = QApplication.instance() or QApplication([])
    panel, peer = RemoteExplorerPanel(theme={}), RemoteExplorerPanel(theme={})
    host = HostConfig(alias='demo-relay', hostname='relay.example.invalid', user='demo', port=22)
    panel._session = SimpleNamespace(host_config=host)
    open_dialog = mock.Mock()
    monkeypatch.setattr(panel, '_show_forwards_dialog', open_dialog)

    def toggle(expected):
        def choose(menu, _pos):
            actions = {action.text(): action for action in menu.actions()}
            assert (t('remote.fwd_menu') in actions) is not expected
            action = actions[t('remote.fwd_show_in_toolbar')]
            assert action.isChecked() is expected
            action.trigger()
        with mock.patch.object(QMenu, 'exec', choose):
            panel._show_settings_menu()

    reopened = None
    try:
        assert panel._forward_btn.isHidden() and peer._forward_btn.isHidden()
        toggle(False)
        assert not panel._forward_btn.isHidden() and not peer._forward_btn.isHidden()
        assert app_config.read_config()[panel.CONFIG_KEY_FORWARD_TOOLBAR] is True
        panel._forward_btn.click()
        open_dialog.assert_called_once_with(host)
        reopened = RemoteExplorerPanel(theme={})
        assert not reopened._forward_btn.isHidden()
        toggle(True)
        assert all(p._forward_btn.isHidden() for p in (panel, peer, reopened))
        assert app_config.read_config()[panel.CONFIG_KEY_FORWARD_TOOLBAR] is False
    finally:
        panel._session = None
        for widget in (panel, peer, reopened):
            if widget is not None:
                widget.close()
                widget.deleteLater()
        app.processEvents()


@pytest.mark.parametrize('dismiss', ['done', 'escape', 'close', 'shortcut', 'toolbar'])
def test_forward_dialog_dismissal_does_not_activate_sibling(activate_test_window, monkeypatch, dismiss):
    from types import SimpleNamespace
    from PyQt6.QtCore import QEvent, QObject, QRect, QTimer, Qt
    from PyQt6.QtGui import QAction, QKeySequence
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QPushButton, QWidget
    from remote_explorer_widget import _FORWARD_DIALOGS, _ForwardDialogOverlay, RemoteExplorerPanel, t

    app = QApplication.instance() or QApplication([])
    sibling = QWidget()
    owner = QWidget()
    owner.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
    owner.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    close_window = QAction(owner)
    close_window.setShortcut(QKeySequence.StandardKey.Close)
    close_window.triggered.connect(owner.close)
    owner.addAction(close_window)
    panel = RemoteExplorerPanel(theme={}, parent=owner)
    peer_panel = RemoteExplorerPanel(theme={}, parent=sibling)
    host = HostConfig(alias='demo-relay', hostname='relay.example.invalid', user='demo', port=22)
    monkeypatch.setattr(ssh_control, 'is_supported', lambda: True)
    monkeypatch.setattr(panel, '_ensure_master_interactive', lambda _host: True)
    monkeypatch.setattr(panel, '_run_blocking', lambda _fn, _label, **_kwargs: [])
    monkeypatch.setattr(panel, '_save_forwards', mock.Mock())
    monkeypatch.setattr(peer_panel, '_ensure_master_interactive', mock.Mock())

    sibling.show()
    owner.resize(600, 425)
    owner.show()
    activate_test_window(owner)

    sibling_activations = []

    def record_focus(window):
        if window is sibling.windowHandle():
            sibling_activations.append(True)

    app.focusWindowChanged.connect(record_focus)
    native_dialogs = []
    opening_events = []

    class OpeningWatcher(QObject):
        def eventFilter(self, widget, event):
            if isinstance(widget, QPushButton) and event.type() == QEvent.Type.Show and widget.isWindow():
                opening_events.append(widget.text())
            elif widget is owner and event.type() == QEvent.Type.WindowDeactivate:
                opening_events.append('owner lost activation')
            return False

    opening_watcher = OpeningWatcher()
    watchdog = QTimer()
    watchdog.setSingleShot(True)

    def close_unexpected_sheet():
        modal = app.activeModalWidget()
        if modal:
            native_dialogs.append(True)
            modal.reject()

    watchdog.timeout.connect(close_unexpected_sheet)
    try:
        if dismiss == 'done':
            panel._session = SimpleNamespace(host_config=host)

            def choose_forwarding():
                menu = app.activePopupWidget()
                action = next(action for action in menu.actions() if action.text() == t('remote.fwd_menu'))
                QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())

            QTimer.singleShot(50, choose_forwarding)
        if dismiss == 'toolbar':
            panel._session = SimpleNamespace(host_config=host)
            panel._forward_on_toolbar = True
            panel._sync_forward_toolbar()
            panel._show_tree_view()
            assert panel._forward_btn.isVisible()
        corner = QRect(owner.width() - 12, 3, 8, 8)
        before_opening = owner.grab(corner).toImage()
        watchdog.start(150)
        if dismiss == 'done':
            panel._show_settings_menu()
        elif dismiss == 'toolbar':
            app.installEventFilter(opening_watcher)
            try:
                QTest.mouseClick(panel._forward_btn, Qt.MouseButton.LeftButton)
                app.processEvents()
            finally:
                app.removeEventFilter(opening_watcher)
            assert not opening_events
        else:
            panel._show_forwards_dialog(host)
        watchdog.stop()
        assert not native_dialogs
        dialog = _FORWARD_DIALOGS[host.alias]
        assert owner.grab(corner).toImage() == before_opening
        assert isinstance(owner.childAt(corner.center()), _ForwardDialogOverlay)
        peer_panel._show_forwards_dialog(host)
        assert _FORWARD_DIALOGS[host.alias] is dialog
        peer_panel._ensure_master_interactive.assert_not_called()
        app.processEvents()
        assert not dialog.isWindow()
        assert app.activeWindow() is owner
        button = dialog.findChild(QPushButton, 'ok')
        assert button.hasFocus()
        for _ in range(32):
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_Tab)
            assert dialog.isAncestorOf(app.focusWidget())
        app.processEvents()
        assert app.activeWindow() is owner
        # Observe the dismissal itself after the window manager has processed
        # show/activation events from opening and reselecting the editor.
        sibling_activations.clear()
        if dismiss == 'done':
            button.setFocus()
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        elif dismiss == 'escape':
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_Escape)
        elif dismiss == 'shortcut':
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
        else:
            dialog.close()
        app.processEvents()
        assert owner.isVisible()
        assert app.activeWindow() is owner
        assert not sibling_activations
        assert host.alias not in _FORWARD_DIALOGS
        panel._save_forwards.assert_called_once()
    finally:
        app.focusWindowChanged.disconnect(record_focus)
        panel._session = None
        owner.close()
        sibling.close()


@pytest.mark.parametrize('step_name, show_progress', [
    ('check', False), ('connect', True), ('check', True), ('riders', True), ('refresh', True),
    ('statuses', False), ('statuses', True), ('statuses-error', True),
])
def test_toolbar_prepares_forwarding_without_flashing_a_progress_window(
        monkeypatch, step_name, show_progress):
    import threading
    from types import SimpleNamespace
    from PyQt6.QtCore import QEvent, QObject, QTimer, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QMainWindow, QProgressDialog
    import remote_explorer_widget as remote

    app = QApplication.instance() or QApplication([])
    owner = QMainWindow()
    owner.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    owner.statusBar()
    panel = remote.RemoteExplorerPanel(theme={}, parent=owner)
    owner.setCentralWidget(panel)
    host = HostConfig(alias='demo-relay', hostname='relay.example.invalid', user='demo', port=22)
    panel._session = SimpleNamespace(host_config=host)
    ready = threading.Event()
    status_messages = []
    owner.statusBar().messageChanged.connect(status_messages.append)
    first_frames = []

    class EditorWatcher(QObject):
        def eventFilter(self, widget, event):
            if isinstance(widget, remote._ForwardsDialog) and event.type() == QEvent.Type.Show:
                first_frames.append([widget._list.item(i).text() for i in range(widget._list.count())])
            return False

    watcher = EditorWatcher()
    progress_dialog = mock.Mock(wraps=QProgressDialog)
    monkeypatch.setattr(remote, 'QProgressDialog', progress_dialog)

    def prepare(_host, **_kwargs):
        assert ready.wait(5)
        if step_name == 'riders':
            return []

    def read_statuses(_host, specs):
        assert specs == [_RULE]
        assert ready.wait(5)
        if step_name == 'statuses-error':
            raise RuntimeError('Simulated status failure')
        return ['running']

    def click_again():
        panel._show_forwards_dialog(host)

    prepare_master = mock.Mock(side_effect=prepare)
    monkeypatch.setattr(ssh_control, 'is_supported', lambda: True)
    monkeypatch.setattr(ssh_control, 'master_socket_exists', lambda _host: step_name != 'connect')
    # Keep every SSH operation local to this test so only the selected step is slow.
    monkeypatch.setattr(ssh_control, 'ensure_master', lambda _host, **_kwargs: 'demo-socket')
    monkeypatch.setattr(ssh_control, 'master_is_pre_qos', lambda _host: step_name in ('riders', 'refresh'))
    monkeypatch.setattr(ssh_control, 'master_riders', lambda _host: [])
    monkeypatch.setattr(ssh_control, 'refresh_master', lambda _host, **_kwargs: 'demo-socket')
    monkeypatch.setattr(ssh_control, 'forward_statuses', lambda _host, _specs: [])
    if step_name.startswith('statuses'):
        prepare_master = mock.Mock(side_effect=read_statuses)
        monkeypatch.setattr(ssh_control, 'forward_statuses', prepare_master)
        monkeypatch.setattr(panel, '_load_forwards', lambda _alias: [dict(_RULE)])
    else:
        step = {'connect': 'ensure_master', 'check': 'master_is_pre_qos',
                'riders': 'master_riders', 'refresh': 'refresh_master'}
        monkeypatch.setattr(ssh_control, step[step_name], prepare_master)
    warning = mock.Mock()
    monkeypatch.setattr(remote.QMessageBox, 'warning', warning)
    monkeypatch.setattr(panel, 'get_cached_password', lambda _host: '')
    monkeypatch.setattr(panel, '_is_mfa_host', lambda _alias: False)
    monkeypatch.setattr(panel, '_save_forwards', mock.Mock())
    panel._forward_on_toolbar = True
    panel._sync_forward_toolbar()
    panel._show_tree_view()
    owner.resize(780, 530)
    owner.show()
    app.processEvents()
    app.installEventFilter(watcher)
    try:
        QTimer.singleShot(50, click_again)
        QTimer.singleShot(700 if show_progress else 150, ready.set)
        QTest.mouseClick(panel._forward_btn, Qt.MouseButton.LeftButton)
        progress_dialog.assert_not_called()
        warning.assert_not_called()
        if show_progress:
            assert len(status_messages) == 2
            assert status_messages[0] and status_messages[1] == ''
        else:
            assert not status_messages
        assert owner.statusBar().currentMessage() == ''
        prepare_master.assert_called_once()
        dialog = remote._FORWARD_DIALOGS[host.alias]
        assert dialog.isVisible()
        assert dialog.window() is owner
        assert len(first_frames) == 1
        if step_name.startswith('statuses'):
            state = 'unknown' if step_name == 'statuses-error' else 'running'
            assert first_frames[0][0].endswith(remote.t(f'remote.fwd_state_{state}'))
        dialog.reject()
    finally:
        app.removeEventFilter(watcher)
        panel._session = None
        owner.close()
        owner.deleteLater()


def test_slow_forward_open_keeps_the_window_selected_during_the_wait(
        activate_test_window, monkeypatch):
    from threading import Event
    from types import SimpleNamespace
    from PyQt6.QtCore import QTimer, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QWidget
    import remote_explorer_widget as remote

    app = QApplication.instance() or QApplication([])
    owner, other = QWidget(), QWidget()
    panel = remote.RemoteExplorerPanel(theme={}, parent=owner)
    host = HostConfig(alias='demo-relay', hostname='relay.example.invalid', user='demo', port=22)
    panel._session = SimpleNamespace(host_config=host)
    panel._forward_on_toolbar = True
    panel._show_tree_view()
    released = Event()
    switched = []

    def read_statuses(_host, _rules):
        assert released.wait(5)
        return ['running']

    def switch_window():
        try:
            activate_test_window(other)
            switched.append(app.activeWindow() is other)
        except AssertionError as exc:
            switched.append(exc)
        finally:
            released.set()

    monkeypatch.setattr(ssh_control, 'is_supported', lambda: True)
    monkeypatch.setattr(ssh_control, 'forward_statuses', read_statuses)
    monkeypatch.setattr(panel, '_ensure_master_interactive', lambda _host: True)
    monkeypatch.setattr(panel, '_load_forwards', lambda _alias: [dict(_RULE)])
    monkeypatch.setattr(panel, '_save_forwards', mock.Mock())
    panel._sync_forward_toolbar()
    other.show()
    owner.resize(780, 530)
    owner.show()
    try:
        activate_test_window(owner)
        QTimer.singleShot(75, switch_window)
        QTest.mouseClick(panel._forward_btn, Qt.MouseButton.LeftButton)
        app.processEvents()
        assert switched == [True]
        assert app.activeWindow() is other
        dialog = remote._FORWARD_DIALOGS[host.alias]
        assert dialog.isVisible() and dialog.window() is owner
    finally:
        panel._session = None
        owner.close()
        other.close()
        owner.deleteLater()
        other.deleteLater()


class RemoteForwardBadgeTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import remote_explorer_widget as rew
        self.rew = rew
        rew._ACTIVE_FORWARDS.clear()
        self.addCleanup(rew._ACTIVE_FORWARDS.clear)
        self.hosts = [
            HostConfig(alias="alpha", hostname="10.0.0.2", user="b", port=22),
            HostConfig(alias="zebra", hostname="10.0.0.9", user="a", port=22),
        ]

    def _panel(self):
        panel = self.rew.RemoteExplorerPanel(theme={})
        panel._hosts = list(self.hosts)
        panel._extra_hosts = []
        panel._load_forwards = lambda alias: [dict(_RULE)] if alias == "alpha" else []
        self.addCleanup(panel.deleteLater)
        return panel

    @staticmethod
    def _texts(panel):
        lst = panel._hosts_list
        return {lst.item(i).data(self_role()).alias: lst.item(i)
                for i in range(lst.count())}

    def test_badge_shown_for_host_with_active_forward(self):
        panel = self._panel()
        key = self.rew._ForwardsDialog.rule_key(_RULE)
        panel._active_forwards["alpha"] = {key}
        with mock.patch.object(ssh_control, 'master_socket_exists', return_value=True):
            panel._populate_hosts_list()
        items = self._texts(panel)
        self.assertIn("🔀 1", items["alpha"].text())
        self.assertIn("8080", items["alpha"].toolTip())
        self.assertNotIn("🔀", items["zebra"].text())
        self.assertEqual(items["zebra"].toolTip(), "")

    def test_badge_gone_when_master_socket_missing(self):
        panel = self._panel()
        panel._active_forwards["alpha"] = {self.rew._ForwardsDialog.rule_key(_RULE)}
        with mock.patch.object(ssh_control, 'master_socket_exists', return_value=False):
            panel._populate_hosts_list()
        self.assertNotIn("🔀", self._texts(panel)["alpha"].text())
        self.assertNotIn("alpha", panel._active_forwards)   # 陈旧登记被清掉

    def test_independent_auto_rule_stays_shared_across_two_windows(self):
        import threading
        from PyQt6.QtTest import QTest

        first = self._panel()
        second = self._panel()
        host = self.hosts[0]
        rule = dict(_RULE, auto=True)
        running = []
        calls = []
        started = threading.Event()
        proceed = threading.Event()

        def apply(selected_host, spec, cancel=False):
            calls.append((selected_host, spec, cancel))
            started.set()
            assert proceed.wait(3)
            running.append((spec, 'running'))

        for panel in (first, second):
            panel._load_forwards = lambda _alias: [rule]
            panel._run_blocking = lambda fn, _label: fn()
            panel._populate_hosts_list()
        backend = self.rew.independent_forward
        with mock.patch.object(backend, 'is_supported', return_value=True), \
             mock.patch.object(ssh_control, 'is_supported', return_value=False), \
             mock.patch.object(backend.tunnels, 'rules', side_effect=lambda _host: running.copy()), \
             mock.patch.object(backend.tunnels, 'apply', side_effect=apply):
            first._auto_apply_forwards(host)
            self.assertTrue(started.wait(3))
            second._auto_apply_forwards(host)
            proceed.set()
            for _ in range(100):
                if '🔀 1' in self._texts(second)['alpha'].text():
                    break
                QTest.qWait(10)
            self.assertEqual(calls, [(host, rule, False)])
            self.assertIn('🔀 1', self._texts(second)['alpha'].text())
            running.clear()
            for panel in (first, second):
                panel._refresh_independent_badges()
                self.assertNotIn('🔀', self._texts(panel)['alpha'].text())

    def test_reopened_editor_can_stop_a_live_rule_that_was_never_saved(self):
        panel = self._panel()
        host = self.hosts[0]
        panel._load_forwards = lambda _alias: []
        panel._run_blocking = lambda fn, _label, **_kwargs: fn()
        panel._save_forwards = mock.Mock()
        backend = self.rew.independent_forward
        live = [(dict(_RULE), 'running')]

        def stop(selected_host, spec, cancel=False):
            self.assertEqual((selected_host, spec, cancel), (host, _RULE, True))
            live.clear()

        with mock.patch.object(backend, 'is_supported', return_value=True), \
             mock.patch.object(ssh_control, 'is_supported', return_value=False), \
             mock.patch.object(backend.tunnels, 'rules', side_effect=lambda _host: live.copy()), \
             mock.patch.object(backend.tunnels, 'apply', side_effect=stop):
            panel._show_forwards_dialog(host)
            dialog = self.rew._FORWARD_DIALOGS[host.alias]
            try:
                self.assertEqual(dialog.rules(), [_RULE])
                self.assertTrue(dialog._apply_selected(True))
                self.assertFalse(live)
            finally:
                dialog.reject()

    def test_host_rename_does_not_orphan_an_independent_tunnel(self):
        panel = self._panel()
        host = self.hosts[0]
        backend = self.rew.independent_forward
        with mock.patch.object(backend, 'is_supported', return_value=True), \
             mock.patch.object(backend.tunnels, 'rules', return_value=[(_RULE, 'running')]), \
             mock.patch.object(self.rew, 'rename_ssh_config_host') as rename, \
             mock.patch.object(self.rew.QMessageBox, 'information') as advise:
            panel._apply_host_rename(host, 'sample-alias')
            rename.assert_not_called()
            advise.assert_called_once()

    def test_forward_count_stays_at_visible_edge_during_resize_and_scroll(self):
        panel = self._panel()
        panel._hosts = [HostConfig(alias="catalog", hostname="shelf-" * 35 + "archive.invalid",
                                   user="reader", port=22)]
        panel._populate_hosts_list()
        view = panel._hosts_list
        view.setParent(None)
        self.addCleanup(view.deleteLater)
        if sys.platform == "win32" and self.app.platformName() == "offscreen":
            # The Windows offscreen plugin may draw the same missing glyph for
            # every digit. Load the system UI font for this pixel comparison.
            from PyQt6.QtGui import QFontDatabase
            path = os.path.join(os.environ["WINDIR"], "Fonts", "segoeui.ttf")
            font_id = QFontDatabase.addApplicationFont(path)
            self.assertGreaterEqual(font_id, 0)
            self.addCleanup(QFontDatabase.removeApplicationFont, font_id)
            font = view.font()
            font.setFamily(QFontDatabase.applicationFontFamilies(font_id)[0])
            view.setFont(font)
        view.show()
        item = view.item(0)
        expected = {}
        for width in (320, 140, 220):
            view.resize(width, 80)
            self.app.processEvents()
            bar = view.horizontalScrollBar()
            self.assertGreater(bar.maximum(), 0)
            for selected in (True, False):
                item.setSelected(selected)
                for offset in (0, bar.maximum() // 2, bar.maximum()):
                    bar.setValue(offset)
                    for count in (1, 2):
                        panel._set_forward_badge(item, [_RULE] * count)
                        self.app.processEvents()
                        row = view.visualItemRect(item).intersected(view.viewport().rect())
                        # Grab through the live viewport in logical pixels (also at high DPI).
                        strip = row.adjusted(row.width() - 30, 2, -2, -2)
                        pixels = view.viewport().grab(strip).toImage()
                        key = selected, count
                        if key in expected:
                            self.assertEqual(pixels, expected[key], (width, offset, key))
                        expected[key] = pixels
                    self.assertNotEqual(expected[selected, 1], expected[selected, 2])

    def test_start_and_stop_in_open_dialog_update_other_panel_in_place(self):
        a = self._panel()
        b = self._panel()
        c = self._panel()
        for panel in (a, b, c):
            panel._populate_hosts_list()
        b_items = self._texts(b)
        b._hosts_list.setCurrentItem(b_items["zebra"])
        # 新增但尚未保存的规则仍能在其他窗口显示准确的监听和目标。
        spec = dict(_RULE, dest_port="8768")
        host = self.hosts[0]

        def exercise_open_dialog(dialog):
            dialog._list.setCurrentItem(dialog._add_item(spec))
            self.assertTrue(dialog._apply_selected(False))
            for panel in (a, b, c):
                alpha = self._texts(panel)["alpha"]
                self.assertIn("🔀 1", alpha.text())
                self.assertIn("8768", alpha.toolTip())
                self.assertNotIn("🔀", self._texts(panel)["zebra"].text())
            self.assertIs(self._texts(b)["alpha"], b_items["alpha"])
            self.assertIs(b._hosts_list.currentItem(), b_items["zebra"])
            self.assertTrue(dialog._apply_selected(True))
            for panel in (a, b, c):
                alpha = self._texts(panel)["alpha"]
                self.assertNotIn("🔀", alpha.text())
                self.assertEqual(alpha.toolTip(), "")

        with mock.patch.object(ssh_control, 'master_socket_exists', return_value=True), \
             mock.patch.object(ssh_control, 'is_supported', return_value=True), \
             mock.patch.object(ssh_control, 'forward_statuses', return_value=['stopped']), \
             mock.patch.object(ssh_control, 'forward_apply') as apply, \
             mock.patch.object(a, '_ensure_master_interactive', return_value=True), \
             mock.patch.object(a, '_run_blocking', side_effect=lambda fn, _label, **_kwargs: fn()), \
             mock.patch.object(a, '_save_forwards'):
            a._show_forwards_dialog(host)
            dialog = self.rew._FORWARD_DIALOGS[host.alias]
            try:
                exercise_open_dialog(dialog)
            finally:
                dialog.accept()
        self.assertEqual(apply.call_args_list, [mock.call(host, spec, cancel=False),
                                                mock.call(host, spec, cancel=True)])

    def test_same_host_reuses_open_forward_editor(self):
        first, other = self._panel(), self._panel()
        host = self.hosts[0]
        dialogs = []

        with mock.patch.object(ssh_control, 'is_supported', return_value=True), \
             mock.patch.object(first, '_ensure_master_interactive', return_value=True), \
             mock.patch.object(first, '_run_blocking', return_value=['stopped']), \
             mock.patch.object(first, '_save_forwards'), \
             mock.patch.object(other, '_ensure_master_interactive') as connect_other:
            for _ in range(2):
                first._show_forwards_dialog(host)
                dialog = self.rew._FORWARD_DIALOGS[host.alias]
                try:
                    dialogs.append(dialog)
                    other._show_forwards_dialog(host)
                    self.assertIs(self.rew._FORWARD_DIALOGS[host.alias], dialog)
                finally:
                    dialog.accept()
        connect_other.assert_not_called()
        self.assertEqual(len(dialogs), 2)
        self.assertIsNot(dialogs[0], dialogs[1])

    @unittest.skipUnless(sys.platform == 'win32', 'Windows OpenSSH compatibility')
    def test_windows_without_controlmaster_does_not_open_forward_editor(self):
        from message_box import MessageBox as QMessageBox

        panel = self._panel()
        host = self.hosts[0]
        self.assertFalse(ssh_control.is_supported())
        with mock.patch.object(QMessageBox, 'information') as unsupported, \
             mock.patch.object(panel, '_ensure_master_interactive') as connect:
            panel._show_forwards_dialog(host)
        unsupported.assert_called_once()
        connect.assert_not_called()
        self.assertNotIn(host.alias, self.rew._FORWARD_DIALOGS)

    def test_automatic_start_and_master_drop_update_other_panel(self):
        a = self._panel()
        b = self._panel()
        b._populate_hosts_list()
        host = self.hosts[0]
        with mock.patch.object(ssh_control, 'is_supported', return_value=True), \
             mock.patch.object(ssh_control, 'master_socket_exists', return_value=True), \
             mock.patch.object(ssh_control, 'forward_statuses', return_value=['stopped']), \
             mock.patch.object(ssh_control, 'forward_apply'), \
             mock.patch.object(ssh_control, 'master_exit', return_value=True), \
             mock.patch.object(a, '_refresh_pre_qos_master'), \
             mock.patch.object(a, '_load_forwards', return_value=[dict(_RULE, auto=True)]), \
             mock.patch.object(a, '_run_blocking', side_effect=lambda fn, _label: fn()):
            a._auto_apply_forwards(host)
            self.assertIn("🔀 1", self._texts(b)["alpha"].text())
            a._drop_master(host)
            self.assertNotIn("🔀", self._texts(b)["alpha"].text())

    def test_forget_on_master_drop(self):
        panel = self._panel()
        panel._active_forwards["alpha"] = {self.rew._ForwardsDialog.rule_key(_RULE)}
        with mock.patch.object(ssh_control, 'master_exit', return_value=True), \
             mock.patch.object(ssh_control, 'master_socket_exists', return_value=True):
            panel._populate_hosts_list()
            panel._drop_master(self.hosts[0])
        self.assertNotIn("alpha", panel._active_forwards)
        self.assertNotIn("🔀", self._texts(panel)["alpha"].text())


def self_role():
    import remote_explorer_widget as rew
    return rew._ROLE_ENTRY


if __name__ == '__main__':
    unittest.main()
