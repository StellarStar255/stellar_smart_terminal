"""预设是全局配置：一个窗口改了预设，其它已开窗口的下拉框要立刻跟上。

以前每个窗口启动时各读一份预设进内存，管理框只刷新自己那个窗口，
其它窗口要重启才能看到新预设（用户在双窗口下实测）。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_preset_sync_windows.py -v
"""
import os
import sys
import unittest
from contextlib import ExitStack
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402


def _preset(name):
    return {'name': name, 'command': f'echo {name}', 'working_dir': ''}


class PresetSyncAcrossWindowsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import main_window
        from utils import get_config_path

        # unittest discover 不加载 conftest。隔离读写路径，包括已导入的窗口类缓存。
        stack = ExitStack()
        self.addCleanup(stack.close)
        data = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, STELLAR_DATA_DIR=data))
        stack.enter_context(patch.object(main_window.MainWindow, 'CONFIG_FILE', get_config_path()))
        self.windows = []
        for _ in range(2):
            w = main_window.MainWindow()
            w.presets = [_preset('zsh'), _preset('Claude')]
            w._presets_modified = False
            w.last_preset_index = 1
            w._populate_presets()
            w.show()
            self.windows.append(w)
        self.app.processEvents()

    def tearDown(self):
        for w in self.windows:
            w.close()
            w.deleteLater()
        for _ in range(5):
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()

    @staticmethod
    def _names(w):
        return [w.preset_combo.itemText(i) for i in range(w.preset_combo.count())]

    def test_confirm_before_run_guards_palette_and_start(self):
        from PyQt6.QtWidgets import QMessageBox
        w = self.windows[0]
        preset = w.presets[w.preset_combo.currentIndex()]
        preset.update(commands=['echo first', 'echo second'], confirm_before_run=True)
        entry = next(e for e in w._quick_command_palette_entries() if e.title == preset['name'])
        with patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Cancel) as prompt, \
                patch.object(w.terminal, '_execute_commands') as execute, \
                patch.object(w.terminal, 'start_process') as start:
            entry.run()
            w._start_session()
            self.assertEqual(prompt.call_count, 2)
            self.assertTrue(w.start_btn.isEnabled())
            execute.assert_not_called()
            start.assert_not_called()
            prompt.return_value = QMessageBox.StandardButton.Yes
            entry.run()
            execute.assert_called_once_with(preset['commands'], on_delivered=ANY)

    def test_history_insert_waits_for_enter(self):
        from dialogs import get_default_shell
        from history_dialog import HistoryDialog
        from pathlib import Path
        from PyQt6.QtTest import QTest
        window = self.windows[0]
        term = window.terminal
        with TemporaryDirectory() as root:
            try:
                shell = [get_default_shell()] if sys.platform == "win32" else ["/bin/sh", "-i"]
                term.start_process(shell, cwd=root)
                for _ in range(150):
                    if term.is_running():
                        break
                    QTest.qWait(20)
                dialog = HistoryDialog(window.session_manager, window)
                dialog._insert_line("echo tulip>garden")
                QTest.qWait(300)
                path = Path(root, "garden")
                self.assertFalse(path.exists())
                term.send_text("\r")
                for _ in range(150):
                    if path.exists() and path.stat().st_size:
                        break
                    QTest.qWait(20)
                self.assertEqual(path.read_text().strip(), "tulip")
                # ConPTY can still hold the working directory while shutting
                # down. Let the test shell exit before removing its directory.
                term.send_text("exit\r")
                for _ in range(250):
                    if not term.is_running():
                        break
                    QTest.qWait(20)
                self.assertFalse(term.is_running(), "Temporary shell did not exit")
                dialog.deleteLater()
            finally:
                term.stop_process()

    def test_new_preset_shows_up_in_other_window(self):
        a, b = self.windows
        self.assertEqual(b.preset_combo.currentText(), 'Claude')

        a._apply_edited_presets([_preset('zsh'), _preset('Claude'),
                                 _preset('Claude (with proxy 10808)')])

        self.assertIn('Claude (with proxy 10808)', self._names(b))
        self.assertEqual(b.presets, a.presets)
        self.assertIsNot(b.presets, a.presets)          # 各窗口独立副本
        # 接收方只是采用磁盘内容，不能被标成「本窗口改过」
        self.assertFalse(b._presets_modified)
        # 成功落盘后清除脏标记，防止退出时重新覆盖磁盘新版本。
        self.assertFalse(a._presets_modified)
        # B 窗口原先选着 Claude，同步后仍选 Claude
        self.assertEqual(b.preset_combo.currentText(), 'Claude')

    def test_palette_finds_navigator_settings_and_changes_the_existing_preference(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        import app_config
        from i18n import t
        from main_window import MainWindow
        from window_navigator import WindowNavigatorPanel

        window = self.windows[0]
        window.presets = [{'name': 'History Index Daily Events', 'commands': ['echo sample']}]
        palette = window.command_palette
        label = t('window.edge_auto_hide')
        original_edge_setting = app_config.read_config().get('navigator_edge_auto_hide', True)
        self.addCleanup(app_config.update_config, {'navigator_edge_auto_hide': original_edge_setting})
        with patch.object(MainWindow, '_global_window_navigator', None), \
                patch.object(WindowNavigatorPanel, 'supports_screen_edge_hiding', return_value=True):
            app_config.update_config({'navigator_edge_auto_hide': True})
            for query in ('auto hide', 'hide navigator', 'navigation auto hide', 'auto hide navigetion', '贴边'):
                self.assertIn(label, [entry.title for entry in palette._rank(query)])
            for query in ('hide navigator', 'hide navigation', 'hide navigetion'):
                self.assertEqual(palette._rank(query)[0].title, t('window.show_floating'))
            self.assertNotIn(label, [entry.title for entry in palette._rank('auto hide database')])
            matches = palette._rank('hide', limit=100)
            setting = next(i for i, item in enumerate(matches) if item.title == label)
            weak_preset = next(i for i, item in enumerate(matches) if item.title == 'History Index Daily Events')
            self.assertLess(setting, weak_preset)
            self.assertFalse(any(entry.setting_state for entry in palette._rank('')))

            window.activateWindow()
            QApplication.setActiveWindow(window)
            palette.focus_search()
            palette.line_edit.setText('贴边')
            self.assertIn(t('window.navigator_title'), palette.list_widget.currentItem().text())
            self.assertIn(t('status.enabled'), palette.list_widget.currentItem().text())
            QTest.keyClick(palette.line_edit, Qt.Key.Key_Return)
            self.assertFalse(app_config.read_config()['navigator_edge_auto_hide'])
            self.assertEqual(palette._rank('贴边')[0].setting_state, t('status.disabled'))

        with patch.object(WindowNavigatorPanel, 'supports_screen_edge_hiding', return_value=False):
            self.assertNotIn(label, [entry.title for entry in palette._rank('贴边')])

    def test_palette_distinguishes_local_and_remote_hidden_files(self):
        import app_config
        from i18n import t

        window = self.windows[0]
        explorer = window._ensure_explorer_panel()
        remote = window._ensure_remote_panel()
        self.addCleanup(app_config.update_config, {
            'explorer_show_hidden': explorer.is_showing_hidden(),
            'remote_explorer_show_hidden': remote._show_hidden,
        })
        explorer.set_show_hidden(False)
        remote._set_show_hidden(True)
        palette = window.command_palette
        settings = {entry.group: entry for entry in palette._rank('隐藏文件') if entry.setting_state}
        local = settings[t('explorer.title')]
        remote_entry = settings[t('remote.title')]
        self.assertEqual(local.setting_state, t('status.disabled'))
        self.assertEqual(remote_entry.setting_state, t('status.enabled'))
        remote_entry.run()
        self.assertFalse(remote._show_hidden)
        self.assertFalse(explorer.is_showing_hidden())
        local.run()
        self.assertTrue(explorer.is_showing_hidden())
        self.assertFalse(remote._show_hidden)
        config = app_config.read_config()
        self.assertTrue(config['explorer_show_hidden'])
        self.assertFalse(config['remote_explorer_show_hidden'])

    def test_palette_floating_embed_and_compact_use_the_navigator_controls(self):
        from i18n import t
        from main_window import MainWindow

        window = self.windows[0]
        original_mode = MainWindow._navigator_dock_mode
        original_enabled = window._navigator_is_enabled()
        original_compact = window.nav_panel._compact_mode
        palette = window.command_palette

        def setting(query, key):
            return next(entry for entry in palette._rank(query) if entry.title == t(key))

        try:
            MainWindow._set_navigator_dock_mode('embed')
            floating = setting('floating navigator', 'window.show_floating')
            self.assertEqual(floating.setting_state, t('status.disabled'))
            floating.run()
            self.assertEqual(MainWindow._navigator_dock_mode, 'float')
            self.assertTrue(MainWindow._global_window_navigator.navigator_visible())
            floating = setting('hide navigator', 'window.show_floating')
            self.assertEqual(floating.setting_state, t('status.enabled'))
            floating.run()
            self.assertFalse(MainWindow._global_window_navigator.navigator_visible())

            setting('embed navigator', 'window.embed_checkbox').run()
            self.assertEqual(MainWindow._navigator_dock_mode, 'embed')
            setting('compact navigator', 'window.compact_display').run()
            self.assertEqual(window.nav_panel._compact_mode, not original_compact)
        finally:
            window.nav_panel._toggle_compact_mode(original_compact)
            MainWindow._set_navigator_dock_mode(original_mode)
            window.window_nav_checkbox.setChecked(original_enabled)

    def test_palette_finds_quick_commands_in_current_project_and_active_terminal(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from i18n import t

        window, other = self.windows
        window.active_terminal = window.terminal
        window.presets = [{'name': 'Attach globally', 'commands': ['tmux attach -t global']}]
        window.local_presets = [{'name': 'Training', 'commands': ['tmux attach -t project_one']}]
        palette = window.command_palette
        results = palette._rank('tmux attach')
        self.assertEqual({entry.group for entry in results},
                         {t('palette.quick_commands_global'), t('ctx.local_quick_commands')})
        stale, = palette._rank('project_one')
        window._window_cwd = '/tmp/second-project'
        window.local_presets = [{'name': 'Training', 'commands': ['tmux attach -t project_two']}]

        with patch.object(window.terminal, '_execute_commands') as execute, \
                patch.object(other.terminal, '_execute_commands') as other_execute:
            stale.run()
            execute.assert_not_called()
            self.assertEqual(palette._rank('project_one'), [])
            window.activateWindow()
            window.terminal.setFocus()
            self.app.processEvents()
            if sys.platform == 'darwin':
                QTest.keyClick(window.terminal, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier)
                self.assertTrue(palette.line_edit.hasFocus())
            else:
                palette.focus_search()
            palette.line_edit.setText('project_two')
            self.assertEqual(palette.list_widget.count(), 1)
            QTest.keyClick(palette.line_edit, Qt.Key.Key_Return)
            execute.assert_called_once_with(['tmux attach -t project_two'], on_delivered=ANY)
            other_execute.assert_not_called()

    def test_open_command_menu_rejects_replaced_preset_and_keeps_duplicate_target(self):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QMenu
        from terminal_mouse import _QuickCommandMenu

        window = self.windows[0]
        terminal = window.terminal
        window.activateWindow()
        terminal.setFocus()
        self.app.processEvents()
        parent = QMenu(terminal)
        def open_results():
            menu = _QuickCommandMenu('Local', parent)
            parent.addMenu(menu)
            terminal._populate_local_commands_menu(menu)
            menu.addAction('Manage')
            terminal._fit_quick_command_menu(menu, QPoint(30, 30))
            parent.popup(QPoint(30, 30))
            menu.popup(QPoint(200, 30))
            self.app.processEvents()
            if not menu.search_toggle.isChecked():
                menu.search_toggle.trigger()
            menu.search_box.setText('duplicate')
            return menu

        window.local_presets = [{'name': 'duplicate', 'commands': ['echo first']},
                                {'name': 'duplicate', 'commands': ['echo second']}]
        with patch.object(terminal, '_execute_commands') as execute:
            menu = open_results()
            QTest.keyClick(menu.search_box, Qt.Key.Key_Down)
            QTest.keyClick(menu.search_box, Qt.Key.Key_Return)
            execute.assert_called_once_with(['echo second'], on_delivered=ANY)
            execute.reset_mock()
            menu = open_results()
            window.local_presets = [{'name': 'duplicate', 'commands': ['echo replacement']}]
            QTest.keyClick(menu.search_box, Qt.Key.Key_Return)
            execute.assert_not_called()

    def test_palette_rechecks_command_contents_before_execution(self):
        window = self.windows[0]
        preset = {'name': 'same title', 'commands': ['echo original']}
        window.presets = [preset]
        entry, = window.command_palette._rank('echo original')
        preset['commands'][0] = 'echo edited'
        with patch.object(window.terminal, '_execute_commands') as execute:
            entry.run()
            execute.assert_not_called()
            current, = window.command_palette._rank('echo edited')
            current.run()
            execute.assert_called_once_with(['echo edited'], on_delivered=ANY)

    def test_open_result_does_not_follow_tab_or_restarted_session(self):
        from i18n import t

        window = self.windows[0]
        first = window.terminal
        window.presets = [{'name': 'Target test', 'commands': ['echo expected']}]
        entry, = window.command_palette._rank('echo expected')
        with patch('terminal_widget.TerminalWidget.start_process'):
            window.shortcut_actions['new_terminal'].trigger()
        window._force_closing = True
        other = window.terminal
        self.assertIsNot(first, other)
        with patch.object(first, '_execute_commands') as first_run, \
                patch.object(other, '_execute_commands') as other_run:
            entry.run()
            first_run.assert_not_called()
            other_run.assert_not_called()
            self.assertEqual(window.statusbar.currentMessage(), t("palette.selection_changed"))
            current, = window.command_palette._rank('echo expected')
            with patch.object(other, '_process_start_token', object()):
                current.run()
                other_run.assert_not_called()

    def test_insert_rechecks_body_after_line_picker(self):
        window = self.windows[0]
        terminal = window.terminal
        preset = {'name': 'Choose line', 'commands': ['echo one', 'echo two']}
        window.presets = [preset]

        def pick(*args):
            preset['commands'].remove('echo two')
            return 'echo two', True

        with patch.object(terminal, 'is_running', return_value=True), \
                patch.object(terminal, 'insert_command_line') as insert, \
                patch('main_window.QInputDialog.getItem', side_effect=pick) as picker:
            entry, = window.command_palette._rank('echo two')
            entry.insert()
            picker.assert_called_once()
            insert.assert_not_called()

    def test_open_result_survives_completion_of_its_own_pending_start(self):
        window = self.windows[0]
        terminal = window.terminal
        window.presets = [{'name': 'Startup', 'commands': ['echo ready']}]
        with patch.object(terminal, '_process_start_token', object()), \
                patch.object(terminal, '_pending_process_start', object()), \
                patch.object(terminal, '_backend', None), \
                patch.object(terminal, '_execute_commands') as execute:
            entry, = window.command_palette._rank('echo ready')
            terminal._pending_process_start = None
            entry.run()  # Start failed, leaving no backend.
            execute.assert_not_called()
            terminal._backend = Mock(is_running=True)
            entry.run()
            execute.assert_called_once_with(['echo ready'], on_delivered=ANY)
            live_entry, = window.command_palette._rank('echo ready')
            terminal._backend.is_running = False
            live_entry.run()
            execute.assert_called_once_with(['echo ready'], on_delivered=ANY)

    def test_palette_preedit_does_not_run_current_result(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QInputMethodEvent
        from PyQt6.QtTest import QTest

        window = self.windows[0]
        window.presets = [{'name': 'IME验证', 'commands': ['echo selected']}]
        window.activateWindow()
        self.app.processEvents()
        palette = window.command_palette
        palette.focus_search()
        field = palette.line_edit
        field.setText('IME')
        with patch.object(window.terminal, '_execute_commands') as execute:
            self.app.sendEvent(field, QInputMethodEvent('yan', []))
            QTest.keyClick(field, Qt.Key.Key_Return)
            execute.assert_not_called()
            self.assertTrue(palette.popup.isVisible())
            commit = QInputMethodEvent()
            commit.setCommitString('验证')
            self.app.sendEvent(field, commit)
            self.assertEqual(field.text(), 'IME验证')
            QTest.keyClick(field, Qt.Key.Key_Return)
            execute.assert_called_once_with(['echo selected'], on_delivered=ANY)

    def test_palette_inserts_one_line_without_submitting(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        window = self.windows[0]
        term = window.terminal
        term.input_buffer = ''
        window.presets = [{'name': 'Prepare', 'commands': ['echo one', 'echo two']}]
        palette = window.command_palette
        backend = SimpleNamespace(is_running=True, write=Mock(return_value=True))
        window.activateWindow()
        term.setFocus()
        self.app.processEvents()
        with patch.object(term, '_backend', backend), \
                patch.object(term, '_is_bracketed_paste_enabled', return_value=False), \
                patch.object(term, '_execute_commands') as execute, \
                patch('main_window.QInputDialog.getItem', return_value=('echo two', True)) as pick:
            palette.focus_search()
            palette.line_edit.setText('Prepare')
            QTest.keyClick(palette.line_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.AltModifier)
            self.assertEqual(pick.call_args.args[3], ['echo one', 'echo two'])
            backend.write.assert_called_once_with(b'echo two')
            self.assertEqual(term.input_buffer, 'echo two')
            for text in ('echo bad\n', 'echo bad\r', 'echo bad\x1b', 'echo bad\t'):
                self.assertFalse(term.insert_command_line(text))
            backend.write.assert_called_once()
            execute.assert_not_called()

    def test_palette_shows_tab_pane_and_foreground_ssh(self):
        from PyQt6.QtCore import QThreadPool
        from PyQt6.QtTest import QTest
        from ssh_session import HostConfig

        window = self.windows[0]
        term = window.terminal
        window.tab_widget.setTabText(window.tab_widget.currentIndex(), 'Experiments')
        term.set_split_label('Training')
        window.presets = [{'name': 'Status', 'commands': ['echo status']}]
        host = HostConfig(alias='training', hostname='host.test', user='user')
        palette = window.command_palette
        window.activateWindow()
        term.setFocus()
        self.app.processEvents()
        backend = SimpleNamespace(_child_pid=21, is_running=True)
        with patch.object(term, '_backend', backend), \
                patch.object(window, '_quick_command_foreground_group', return_value=42) as group, \
                patch.object(window, '_known_remote_hosts', return_value=[host]), \
                patch.object(window, '_ssh_args_under', return_value='ssh user@host.test') as find:
            palette.focus_search()
            palette.line_edit.setText('Status')
            self.assertTrue(QThreadPool.globalInstance().waitForDone(1500))
            self.app.processEvents()
            self.assertIn('Experiments', palette.target_label.text())
            self.assertIn('1 (Training)', palette.target_label.text())
            self.assertIn('SSH training', palette.target_label.text())
            find.assert_called_once_with(21, foreground_group=42)
            group.return_value = 63
            for _ in range(20):
                if 'SSH training' not in palette.target_label.text():
                    break
                QTest.qWait(40)
            self.assertNotIn('SSH training', palette.target_label.text())
            palette._clear_and_hide()

    def test_palette_ssh_probe_can_finish_after_window_is_deleted(self):
        from PyQt6 import sip

        window = self.windows[0]
        backend = SimpleNamespace(_child_pid=21, is_running=True)
        with patch.object(window.terminal, '_backend', backend), \
                patch.object(window, '_quick_command_foreground_group', return_value=42), \
                patch.object(window, '_ssh_args_under', return_value=None), \
                patch('main_window.QThreadPool') as pool:
            window._probe_quick_command_host()
            start = pool.globalInstance.return_value.start
            start.assert_called_once()
            probe, = start.call_args.args

        self.windows.remove(window)
        window.close()
        window.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertTrue(sip.isdeleted(window))
        probe()
        # QApplication shutdown can also destroy the sender before the worker returns.
        sip.delete(window._quick_command_host_result)
        probe()

    def test_ssh_selection_cannot_run_or_insert_into_local_shell(self):
        window = self.windows[0]
        term = window.terminal
        window.presets = [{'name': 'Remote command', 'commands': ['echo target']}]
        backend = SimpleNamespace(is_running=True)
        with patch.object(term, '_backend', backend), \
                patch.object(window, '_quick_command_foreground_group', return_value=42) as group, \
                patch.object(term, '_execute_commands') as execute, \
                patch.object(term, 'insert_command_line') as insert:
            remote, = window.command_palette._rank('echo target')
            group.return_value = 21
            remote.run()
            remote.insert()
            execute.assert_not_called()
            insert.assert_not_called()
            local, = window.command_palette._rank('echo target')
            local.run()
            execute.assert_called_once_with(['echo target'], on_delivered=ANY)

    def test_deferred_palette_input_rechecks_foreground_at_delivery(self):
        window = self.windows[0]
        term = window.terminal
        window.presets = [{'name': 'Remote', 'commands': ['echo target']}]
        queued = []

        def defer(callback):
            queued.append(callback)
            return True

        with patch.object(term, '_backend', SimpleNamespace(is_running=True)), \
                patch.object(window, '_quick_command_foreground_group', return_value=42) as group, \
                patch.object(term, '_execute_commands') as execute, \
                patch.object(term, 'insert_command_line') as insert:
            remote, = window.command_palette._rank('echo target')
            with patch.object(term, '_defer_native_paste_input', side_effect=defer):
                remote.run()
                remote.insert()
            self.assertEqual(len(queued), 2)
            group.return_value = 21
            for callback in queued:
                callback()
            execute.assert_not_called()
            insert.assert_not_called()

    @unittest.skipUnless(hasattr(os, 'tcgetpgrp'), 'requires POSIX PTY job control')
    def test_real_ssh_foreground_exit_does_not_send_selection_to_shell(self):
        import shlex
        import shutil
        import time
        from pathlib import Path
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from ssh_session import HostConfig
        from i18n import t

        if not shutil.which('ssh'):
            self.skipTest('requires the OpenSSH client')
        window = self.windows[0]
        window.activateWindow()
        term = window.terminal
        term.setFocus()
        self.app.processEvents()
        palette = window.command_palette
        window.presets = [{'name': 'RemoteOnly', 'commands': ['echo stale >> received']},
                          {'name': 'LocalOnly', 'commands': ['echo fresh >> received']}]
        host = HostConfig(alias='test-ssh', hostname='palette-test.invalid', user='test')
        decoy = HostConfig(alias='jump', hostname='gateway.invalid', user='ops')

        def wait_for(check):
            deadline = time.monotonic() + 5
            while not check() and time.monotonic() < deadline:
                QTest.qWait(20)
            self.assertTrue(check(), '\n'.join(term.screen.display))

        with TemporaryDirectory() as project, patch.object(window, '_known_remote_hosts', return_value=[decoy, host]):
            try:
                term.start_process(['/bin/sh', '-i'], cwd=project)
                backend = term._backend

                def group():
                    return window._quick_command_foreground_group(backend)

                wait_for(lambda: group() == backend._child_pid)
                palette.focus_search()
                palette.line_edit.setText('RemoteOnly')
                # The wrapper takes the foreground before SSH starts. The local proxy
                # keeps the client alive without a network service or credentials.
                # Let the proxy close the connection on demand. A Ctrl+C during
                # SSH startup may arrive before its signal handlers are ready.
                proxy = Path(project) / 'proxy.sh'
                proxy.write_text("for i in $(seq 1 100); do [ -f done ] && exit 0; sleep 0.1; done\n")
                command = "ssh -F /dev/null -o 'ProxyCommand=sh ./proxy.sh' test@palette-test.invalid echo ops@gateway.invalid"
                term.send_text("sh -c " + shlex.quote("sleep 1.2; exec " + command) + "\r")
                wait_for(lambda: group() not in (None, backend._child_pid))
                wait_for(lambda: getattr(window, '_quick_command_host', None) is not None)
                palette.line_edit.setText('RemoteOn')
                self.assertIn('SSH test-ssh', palette.target_label.text())
                (Path(project) / 'done').touch()
                wait_for(lambda: group() == backend._child_pid)
                wait_for(lambda: palette.target_label.text() == t('palette.selection_changed'))
                QTest.keyClick(palette.line_edit, Qt.Key.Key_Return)
                self.assertEqual(window.statusbar.currentMessage(), t('palette.selection_changed'))
                palette.focus_search()
                palette.line_edit.setText('LocalOnly')
                QTest.keyClick(palette.line_edit, Qt.Key.Key_Return)
                received = Path(project) / 'received'
                wait_for(lambda: received.exists() and 'fresh' in received.read_text())
                self.assertEqual(received.read_text().splitlines(), ['fresh'])
            finally:
                palette._clear_and_hide()
                term.stop_process()

    def test_palette_edit_selects_exact_local_preset_and_saves_it(self):
        from PyQt6.QtWidgets import QDialog
        from dialogs import PresetDialog

        window = self.windows[0]
        term = window.terminal
        palette = window.command_palette
        window.activateWindow()
        term.setFocus()
        self.app.processEvents()
        window.local_presets = [
            {'name': 'Port', 'commands': ['echo 6006']},
            {'name': 'Port', 'commands': ['echo 7070'], 'pinned': True},
        ]

        def edit(dialog):
            self.assertEqual(dialog.preset_list.currentRow(), 1)
            self.assertEqual(dialog.commands_edit.toPlainText(), 'echo 7070')
            dialog.commands_edit.setPlainText('echo 8120')
            dialog.accept()
            return QDialog.DialogCode.Accepted

        with TemporaryDirectory() as project, patch.object(window, '_window_cwd', project), \
                patch.object(PresetDialog, 'exec', edit), \
                patch.object(term, '_execute_commands') as execute:
            palette.focus_search()
            palette.line_edit.setText('7070')
            palette.edit_button.click()
            execute.assert_not_called()
            window._load_local_commands()
            self.assertEqual(window.local_presets, [
                {'name': 'Port', 'commands': ['echo 6006']},
                {'name': 'Port', 'commands': ['echo 8120'], 'pinned': True},
            ])

    def test_selection_falls_back_when_current_preset_deleted(self):
        a, b = self.windows
        a._apply_edited_presets([_preset('zsh')])
        self.assertEqual(self._names(b), ['zsh'])
        self.assertEqual(b.preset_combo.currentIndex(), 0)

    def test_local_categories_save_reload_and_stay_in_the_current_project(self):
        from PyQt6.QtWidgets import QDialog
        from dialogs import PresetDialog

        first, second = self.windows
        presets = [{'name': 'Count seedlings', 'commands': ['echo seedlings']}]

        def edit(dialog):
            with patch('dialogs.QInputDialog.getText', return_value=('Nursery', True)):
                dialog._edit_category()
            dialog.category_combo.setCurrentIndex(dialog.category_combo.findData('Nursery'))
            dialog.accept()
            return QDialog.DialogCode.Accepted

        with TemporaryDirectory() as project, TemporaryDirectory() as other_project, \
                patch.object(first, '_window_cwd', project), patch.object(second, '_window_cwd', project), \
                patch.object(PresetDialog, 'exec', edit):
            first._load_local_commands()
            second._load_local_commands()
            first.local_presets = presets
            first._manage_local_presets()
            self.assertEqual(first.local_command_categories, ['Nursery'])
            self.assertEqual(second.local_command_categories, ['Nursery'])
            self.assertEqual(second.local_presets, [{**presets[0], 'category': 'Nursery'}])
            with patch.object(second, '_window_cwd', other_project):
                second._load_local_commands()
                self.assertEqual(second.local_command_categories, [])
                self.assertEqual(second.local_presets, [])
            second._load_local_commands()
            self.assertEqual(second.local_presets, first.local_presets)
            self.assertEqual(second.local_command_categories, first.local_command_categories)

    def test_local_category_edits_keep_the_project_consistent_on_conflict_or_write_failure(self):
        from PyQt6.QtWidgets import QDialog
        from dialogs import PresetDialog
        from i18n import t

        first, second = self.windows
        initial = [{'name': 'Count seeds', 'commands': ['echo seeds'], 'category': 'Nursery'}]
        updated = [{**initial[0], 'category': 'Garden'}]
        with TemporaryDirectory() as project, patch.object(first, '_window_cwd', project), \
                patch.object(second, '_window_cwd', project):
            first.local_presets = initial
            first.local_command_categories = ['Nursery']
            self.assertTrue(first._save_local_commands())
            second._load_local_commands()

            def accept_stale_dialog(dialog):
                dialog.category_combo.setCurrentIndex(0)
                second.local_presets = updated
                second.local_command_categories = ['Garden']
                self.assertTrue(second._save_local_commands())
                second._broadcast_local_commands_reload()
                dialog.accept()
                return QDialog.DialogCode.Accepted

            with patch.object(PresetDialog, 'exec', accept_stale_dialog):
                first._manage_local_presets()
            self.assertEqual(first.statusbar.currentMessage(), t('preset.local_presets_changed'))
            self.assertEqual(first.local_presets, updated)
            self.assertEqual(first.local_command_categories, ['Garden'])
            stored = first._get_local_commands_path().read_bytes()

            def accept_without_category(dialog):
                dialog.category_combo.setCurrentIndex(0)
                dialog.accept()
                return QDialog.DialogCode.Accepted

            with patch.object(PresetDialog, 'exec', accept_without_category), \
                    patch('main_window_config.atomic_write_json', return_value=False):
                first._manage_local_presets()
            self.assertEqual(first.local_presets, updated)
            self.assertEqual(first.local_command_categories, ['Garden'])
            self.assertEqual(first._get_local_commands_path().read_bytes(), stored)

    def test_categorized_project_command_reaches_the_real_shell_and_frequency_list(self):
        from pathlib import Path
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication, QMenu
        from dialogs import get_default_shell
        from i18n import t
        from recent_commands import recent_local_presets
        from terminal_mouse import _CommandCategoryMenu

        window = self.windows[0]
        terminal = window.terminal
        preset = {'name': 'Count bulbs', 'commands': ['echo crocus>>received'], 'category': 'Garden'}
        shell = [get_default_shell()] if sys.platform == 'win32' else ['/bin/sh', '-i']

        def open_category(parent, point):
            parent.popup(point)
            action = next(action for action in parent.actions()
                          if action.text() == t('ctx.local_quick_commands'))
            parent.setActiveAction(action)
            QTest.keyClick(parent, Qt.Key.Key_Right)
            menu = action.menu()
            self.assertTrue(QTest.qWaitForWindowExposed(menu))
            listing = menu.command_list
            QTest.keyClick(listing, Qt.Key.Key_Right)
            child = QApplication.activePopupWidget()
            self.assertIsInstance(child, _CommandCategoryMenu)
            self.assertTrue(menu.isVisible())
            QTest.keyClick(child.command_list, Qt.Key.Key_Return)
            self.assertFalse(menu.isVisible())
            self.assertFalse(parent.isVisible())

        with TemporaryDirectory() as project, patch.object(window, '_quick_command_search', {'local': False}):
            window._on_directory_completion_submitted(project)
            window.local_presets = [preset]
            window.local_command_categories = ['Garden']
            self.assertTrue(window._save_local_commands())
            window._load_local_commands()
            try:
                window.raise_()
                window.activateWindow()
                self.assertTrue(QTest.qWaitForWindowActive(window))
                terminal.setFocus()
                terminal.start_process(shell, cwd=project)
                for _ in range(100):
                    if terminal.is_running():
                        break
                    QTest.qWait(20)
                self.assertTrue(terminal.is_running())
                with patch.object(QMenu, 'exec', open_category):
                    terminal._show_terminal_menu(terminal.mapToGlobal(QPoint(20, 20)), terminal)
                received = Path(project) / 'received'
                for _ in range(150):
                    if received.is_file() and recent_local_presets(project, window.local_presets) == [preset]:
                        break
                    QTest.qWait(20)
                self.assertTrue(received.is_file(), f'{window.statusbar.currentMessage()}\n' +
                                '\n'.join(terminal.screen.display))
                self.assertEqual(received.read_text().splitlines(), ['crocus'])
                self.assertEqual(recent_local_presets(project, window.local_presets), [preset])
                # Wait for ConPTY to release the temporary working directory.
                terminal.send_text("exit\r")
                for _ in range(250):
                    if not terminal.is_running():
                        break
                    QTest.qWait(20)
                self.assertFalse(terminal.is_running(), "Temporary shell did not exit")
            finally:
                terminal.stop_process()

    def test_selection_syncs_both_directions_without_restarting_sessions(self):
        import app_config
        a, b = self.windows
        with patch.object(a, '_start_session') as start_a, \
                patch.object(b, '_start_session') as start_b:
            a.preset_combo.setCurrentIndex(0)
            self.assertEqual(b.preset_combo.currentText(), 'zsh')
            self.assertEqual(b.last_preset_index, 0)
            b.preset_combo.setCurrentIndex(1)
            self.assertEqual(a.preset_combo.currentText(), 'Claude')
            self.assertEqual(a.last_preset_index, 1)
            self.assertEqual(app_config.read_config()['last_preset_index'], 1)
            start_a.assert_not_called()
            start_b.assert_not_called()

    def test_populating_combo_does_not_broadcast_intermediate_selection(self):
        a, b = self.windows
        a._populate_presets()
        self.assertEqual(a.preset_combo.currentText(), 'Claude')
        self.assertEqual(b.preset_combo.currentText(), 'Claude')

    def test_old_workspace_selection_does_not_override_global_default(self):
        a, b = self.windows
        a._apply_restored_window_state({'preset_name': 'zsh'})
        self.assertEqual(a.preset_combo.currentText(), 'Claude')
        self.assertEqual(b.preset_combo.currentText(), 'Claude')


if __name__ == '__main__':
    unittest.main()
