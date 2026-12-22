import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt6.QtGui import QCursor, QHelpEvent, QMouseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMenu, QStyle, QToolButton
from main_window import MainWindow
from terminal_mouse import _FrequentCommandMenu
from recent_commands import forget_local_command, recent_local_presets, remember_local_command


class RecentLocalCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_palette_category_and_usage(self):
        from command_palette import Command, CommandPalette
        from recent_commands import palette_usage
        from app_config import read_config
        with tempfile.TemporaryDirectory() as root:
            presets = [{"name": f"编目{i}", "commands": [f"echo {i}"]} for i in range(24)]
            for index in (21, 23, 23, 22, 21):
                preset = presets[index]
                remember_local_command(root, preset["name"], preset["commands"])
            usage = palette_usage(read_config(), root, presets)
            palette = CommandPalette()
            palette._commands = [Command(p["name"], lambda: None, category="书架",
                                         usage=usage.get(id(p), (0, 0))) for p in presets]
            try:
                for query in ("书架 编目", "编目 书架", "书架", ""):
                    self.assertEqual(len(palette._rank(query)), 24)
                self.assertEqual(palette._rank("书架 编目")[0].title, "编目21")
                self.assertEqual(palette._rank("")[0].title, "编目21")
                self.assertEqual(palette._rank("")[1].title, "编目23")
                self.assertEqual(palette._rank("书架 编目")[1].title, "编目23")
                palette.show()
                self.assertTrue(QTest.qWaitForWindowExposed(palette))
                palette.activateWindow()
                palette.focus_search()
                palette.line_edit.setText("书架 编目")
                palette._refresh_popup(force_show=True)
                self.assertTrue(QTest.qWaitForWindowExposed(palette.popup))
                self.assertEqual(palette.list_widget.count(), 24)
                for row in range(1, 21):
                    QTest.keyClick(palette.line_edit, Qt.Key.Key_Down)
                    # Scrolling can move a new item under a stationary pointer.
                    palette.list_widget.itemEntered.emit(palette.list_widget.item(row - 1))
                    self.assertEqual(palette.list_widget.currentRow(), row)
                self.assertEqual(palette.list_widget.currentRow(), 20)
                QTest.keyClick(palette.line_edit, Qt.Key.Key_Escape)
                self.assertFalse(palette.popup.isVisible())
                palette.close()
            finally:
                palette.deleteLater()

    def test_recent_order_and_limit_survive_a_fresh_process(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, STELLAR_DATA_DIR=folder):
            presets = [{'name': str(i), 'commands': ['echo ' + str(i)]} for i in range(23)]
            for preset in [presets[22], *presets, presets[5], presets[22], presets[21]]:
                remember_local_command(folder, preset['name'], preset['commands'])
            code = (
                "import json, sys; from recent_commands import recent_local_presets; "
                "print(json.dumps([p['name'] for p in recent_local_presets(sys.argv[1], json.load(sys.stdin))]))"
            )
            def read_fresh():
                output = subprocess.check_output(
                    [sys.executable, '-c', code, folder], input=json.dumps(presets), text=True,
                    cwd=Path(__file__).resolve().parents[1])
                return json.loads(output)

            expected = [22, 21, 5] + list(range(20, 5, -1)) + [4, 3]
            self.assertEqual(read_fresh(), [str(i) for i in expected])
            removed = presets[22]
            self.assertTrue(forget_local_command(folder, removed['name'], removed['commands']))
            self.assertEqual(read_fresh(), [str(i) for i in [*expected[1:], 2]])

    def test_old_history_starts_each_used_preset_at_one(self):
        from app_config import update_config_with
        from recent_commands import _preset_key

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, STELLAR_DATA_DIR=folder):
            a, b = [{'name': name, 'commands': [name]} for name in ('A', 'B')]
            keys = [_preset_key(p['name'], p['commands']) for p in (b, a)]
            history = {os.path.normcase(os.path.realpath(folder)): keys}
            update_config_with(lambda config: config.update(recent_local_commands=history))
            self.assertEqual(recent_local_presets(folder, [a, b]), [a, b])
            remember_local_command(folder, b['name'], b['commands'])
            self.assertEqual(recent_local_presets(folder, [a, b]), [b, a])

    def test_forget_legacy_count_is_scoped_and_can_be_recorded_again(self):
        from app_config import update_config
        from recent_commands import _preset_key

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, STELLAR_DATA_DIR=folder):
            root = Path(folder).resolve()
            other = str(root / 'other')
            presets = [{'name': 'Preview', 'commands': [cmd]} for cmd in ('echo lily', 'echo iris')]
            keys = [_preset_key(p['name'], p['commands']) for p in presets]
            update_config({'recent_local_commands': {os.path.normcase(str(root)): keys,
                                                      os.path.normcase(other): keys}})
            first = presets[0]
            for _ in range(2):
                self.assertTrue(forget_local_command(root, first['name'], first['commands']))
            self.assertEqual(recent_local_presets(root, presets), presets[1:])
            self.assertEqual(recent_local_presets(other, presets), presets)
            remember_local_command(root, first['name'], first['commands'])
            self.assertEqual(recent_local_presets(root, presets), presets)

    def test_popup_cross_removes_only_history_and_body_still_runs(self):
        from i18n import t

        app = self.app
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, STELLAR_DATA_DIR=directory):
            window = MainWindow()
            terminal = window.terminal
            window._window_cwd = directory
            window._show_recent_local_commands = True
            presets = [{'name': name, 'commands': ['echo ' + name]}
                       for name in ('A & B', 'Blue', 'Cedar', 'Dune')]
            presets[0]["commands"] = [presets[0]["name"]]
            long_command = 'echo ' + 'spring garden ' * 16 + 'done'
            presets[2] = {'name': long_command, 'commands': [long_command]}
            presets[3]['commands'] = ['echo morning', 'echo evening']
            window.local_presets = presets.copy()

            def exercise(parent, pos):
                parent.popup(pos)
                action = next(a for a in parent.actions() if a.text() == t('ctx.recent_commands'))
                if app.platformName() == 'xcb':
                    self.assertTrue(QTest.qWaitForWindowExposed(parent))
                    QCursor.setPos(parent.mapToGlobal(parent.actionGeometry(action).center()))
                    QTest.qWait(25)
                parent.setActiveAction(action)
                QTest.keyClick(parent, Qt.Key.Key_Right)
                menu = action.menu()
                self.assertTrue(QTest.qWaitForWindowExposed(menu))
                if app.platformName() == 'xcb':
                    for _ in range(60):
                        if app.activePopupWidget() is menu:
                            break
                        QTest.qWait(10)
                    self.assertIs(app.activePopupWidget(), menu)
                for popup in (parent, menu):
                    self.assertEqual(popup.style().styleHint(QStyle.StyleHint.SH_Menu_FlashTriggeredItem,
                                                            None, popup), 0)
                pointer = QCursor.pos()

                def move(point):
                    # Deliver hover and the position polled by the menu from
                    # the same event, independent of native cursor warps.
                    nonlocal pointer
                    pointer = menu.mapToGlobal(point)
                    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(point), QPointF(pointer),
                                        Qt.MouseButton.NoButton, app.mouseButtons(), Qt.KeyboardModifier.NoModifier)
                    app.sendEvent(menu, event)
                    app.processEvents()

                def click(widget):
                    row = widget.parentWidget() if isinstance(widget, QToolButton) else widget
                    move(row.mapTo(menu, row.rect().center()))
                    move(widget.mapTo(menu, widget.rect().center()))
                    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=widget.rect().center())
                    app.processEvents()

                cursor = patch('terminal_mouse.QCursor.pos', side_effect=lambda: pointer)
                cursor.start()
                try:
                    row = menu.actions()[1].defaultWidget()
                    button = row.remove_button
                    rows = [action.defaultWidget() for action in menu.actions()[:-2]]
                    def assert_tooltip_dismissed():
                        self.assertTrue(menu.command_hint is None or not menu.command_hint.isVisible())

                    def request_tooltip(widget, point):
                        move(widget.mapTo(menu, point))
                        target = menu.childAt(widget.mapTo(menu, point))
                        global_point = widget.mapToGlobal(point)
                        app.sendEvent(target, QHelpEvent(QEvent.Type.ToolTip, target.mapFromGlobal(global_point),
                                                         global_point))
                        app.processEvents()

                    request_tooltip(rows[0], rows[0].rect().center())
                    self.assertTrue(menu.command_hint.text().endswith("\nA & B"))
                    request_tooltip(row, row.rect().center())
                    self.assertTrue(menu.command_hint.isVisible())
                    self.assertTrue(menu.command_hint.text().endswith('\n' + presets[1]['commands'][0]))
                    request_tooltip(row.pin_button, row.pin_button.rect().center())
                    self.assertTrue(menu.command_hint.isVisible())
                    self.assertEqual(menu.command_hint.text(), t("ctx.pin_frequent"))
                    request_tooltip(button, button.rect().center())
                    assert_tooltip_dismissed()
                    self.assertNotEqual(rows[2].action.text(), long_command)
                    for extra, command in zip(rows[2:], (long_command, 'echo morning\necho evening')):
                        request_tooltip(extra, extra.rect().center())
                        hint = menu.command_hint
                        self.assertTrue(hint.isVisible())
                        self.assertTrue(hint.text().endswith('\n' + command))
                        self.assertTrue(hint.windowFlags() & Qt.WindowType.WindowTransparentForInput)
                        self.assertIs(app.activePopupWidget(), menu)
                        screen = menu.screen().availableGeometry()
                        self.assertTrue(screen.contains(hint.geometry()))
                        if command == long_command:
                            self.assertEqual(hint.width(), min(520, screen.width() - 8))
                        else:
                            self.assertEqual(hint.width(), hint.sizeHint().width())
                        start = extra.mapTo(menu, extra.rect().center())
                        for offset in (-8, 0, 8):
                            move(start + QPoint(offset, 0))
                            QTest.qWait(30)
                            self.assertTrue(hint.isVisible())
                            self.assertFalse(hint.geometry().contains(pointer))
                        QTest.qWait(420)
                        self.assertTrue(hint.isVisible())
                    request_tooltip(rows[0], rows[0].rect().center())
                    self.assertTrue(menu.command_hint.text().endswith("\nA & B"))
                    bounds = [widget.geometry() for widget in rows]
                    for index in (0, 2, 1, 0, 1, 2):
                        hovered = rows[index]
                        move(hovered.mapTo(menu, hovered.rect().center()))
                        self.assertEqual([widget for widget in rows if widget.remove_button.isVisible()], [hovered])
                        self.assertEqual([widget.geometry() for widget in rows], bounds)
                    move(QPoint(1, 1))
                    self.assertFalse(any(widget.remove_button.isVisible() for widget in rows))
                    move(row.mapTo(menu, row.rect().center()))
                    cross = button.mapTo(menu, button.rect().center())
                    label = row.mapTo(menu, row.rect().center())
                    def assert_transparent_button():
                        image = row.grab().toImage()
                        scale = image.devicePixelRatio()
                        left = button.x()
                        y = int(button.geometry().center().y() * scale)
                        self.assertEqual(image.pixelColor(int((left + 2) * scale), y),
                                         image.pixelColor(int((left - 2) * scale), y))

                    move(cross)
                    assert_transparent_button()
                    star = row.pin_button
                    point = star.mapTo(menu, star.rect().center())
                    QTest.mousePress(star, Qt.MouseButton.LeftButton, pos=star.rect().center())
                    move(label)
                    QTest.mouseRelease(star, Qt.MouseButton.LeftButton, pos=star.mapFrom(menu, label))
                    self.assertFalse(row.pinned)
                    self.assertIs(menu.actions()[1].defaultWidget(), row)
                    QTest.mousePress(row, Qt.MouseButton.LeftButton, pos=row.mapFrom(menu, label))
                    move(point)
                    QTest.mouseRelease(row, Qt.MouseButton.LeftButton, pos=row.mapFrom(menu, point))
                    self.assertTrue(menu.isVisible())
                    execute.assert_not_called()
                    move(cross)
                    for target, press, release in ((button, cross, label), (row, label, cross)):
                        QTest.mousePress(target, Qt.MouseButton.LeftButton, pos=target.mapFrom(menu, press))
                        if target is button:
                            assert_transparent_button()
                        move(release)
                        QTest.mouseRelease(target, Qt.MouseButton.LeftButton, pos=target.mapFrom(menu, release))
                        self.assertTrue(menu.isVisible())
                        self.assertEqual(recent_local_presets(directory, presets), presets)
                        execute.assert_not_called()
                    with patch('terminal_mouse.forget_local_command', return_value=False):
                        click(button)
                        self.assertEqual(len(menu.actions()), 6)
                        execute.assert_not_called()
                    # After a removal, the next row moves under the stationary pointer.
                    with patch('terminal_mouse.QCursor.pos', return_value=menu.mapToGlobal(cross)):
                        click(button)
                        for expected in presets[2:]:
                            replacement = menu.actions()[1].defaultWidget()
                            self.assertIn(expected['name'], replacement.remove_button.accessibleName())
                            self.assertTrue(replacement.remove_button.isVisible())
                            if expected is presets[-1]:
                                first = menu.actions()[0].defaultWidget()
                                move(first.mapTo(menu, first.rect().center()))
                                self.assertFalse(replacement.remove_button.isVisible())
                                move(cross)
                            button_at_pointer = replacement.remove_button
                            QTest.mouseClick(button_at_pointer, Qt.MouseButton.LeftButton,
                                             pos=button_at_pointer.mapFrom(menu, cross))
                            app.processEvents()
                            execute.assert_not_called()
                            self.assertTrue(menu.isVisible())
                    self.assertEqual(recent_local_presets(directory, presets), presets[:1])
                    self.assertEqual(window.local_presets, presets)
                    click(menu.actions()[0].defaultWidget())
                    execute.assert_called_once()
                    self.assertEqual(execute.call_args.args, (presets[0]['commands'],))
                    self.assertFalse(parent.isVisible())
                    previous_width = menu.width()
                    menu.popup(pos)
                    self.assertTrue(QTest.qWaitForWindowExposed(menu))
                    self.assertLess(menu.width(), previous_width)
                    click(menu.actions()[0].defaultWidget().remove_button)
                    self.assertEqual(recent_local_presets(directory, presets), [])
                    self.assertFalse(menu.actions()[0].isEnabled())
                    execute.assert_called_once()
                    menu.close()
                finally:
                    cursor.stop()
                    parent.close()

            try:
                window.show()
                window.raise_()
                window.activateWindow()
                self.assertTrue(QTest.qWaitForWindowActive(window))
                with patch.object(QMenu, 'exec', exercise), patch.object(terminal, '_execute_commands') as execute:
                    bounds = window.screen().availableGeometry()
                    for x in (bounds.left() + 8, bounds.right() - 8):
                        for preset in reversed(presets):
                            forget_local_command(directory, preset['name'], preset['commands'])
                            remember_local_command(directory, preset['name'], preset['commands'])
                        execute.reset_mock()
                        terminal._show_terminal_menu(QPoint(x, bounds.top() + 48), terminal)
            finally:
                window._force_closing = True
                window.close()
                window.deleteLater()
                app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                app.processEvents()

    def test_only_delivered_presets_in_current_directory(self):
        app = self.app
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, STELLAR_DATA_DIR=directory):
            window = MainWindow()
            try:
                terminal = window.terminal
                menu = _FrequentCommandMenu(terminal)
                a, b = [{'name': name, 'commands': ['echo first', 'echo ' + name]} for name in ('A', 'B')]
                window.local_presets = [a, b]
                window.presets = [a]
                window._window_cwd = directory

                def run(preset, cwd):
                    window._quick_command_entry(terminal, preset, cwd, '', lambda: True).run()

                with patch.object(terminal, 'is_running', return_value=True), \
                     patch.object(terminal, '_write_to_backend', return_value=True) as write:
                    run(a, None)
                    terminal.send_text('echo manual\r')
                    with patch('main_window.confirm_preset_run', return_value=False):
                        run(a, directory)
                    write.side_effect = [True, False]
                    run(a, directory)
                    self.assertEqual(recent_local_presets(directory, [a, b]), [a])
                    from recent_commands import frequent_presets
                    self.assertEqual(frequent_presets(directory, [a, b], [a])[0].count, 1)
                    write.side_effect = None
                    run(a, directory)
                    run(b, directory)
                    terminal._populate_recent_commands(menu)
                    self.assertEqual([item.text() for item in menu.actions()[:-2]], ['A', 'B'])
                    menu.actions()[1].trigger()
                    self.assertEqual(recent_local_presets(directory, [a, b]), [b, a])
                    self.assertEqual([g.usage for g in frequent_presets(directory, [a, b], [a])],
                                     [(2, 2), (2, 1)])
                    run(a, directory)
                    self.assertEqual(recent_local_presets(directory, [a, b]), [a, b])
                    window._window_cwd = os.path.join(directory, 'other')
                    terminal._populate_recent_commands(menu)
                    self.assertFalse(menu.actions()[0].isEnabled())
                    self.assertEqual(recent_local_presets(directory, [b]), [b])
            finally:
                window._force_closing = True
                window.close()
                window.deleteLater()
                app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                app.processEvents()


class ProjectCommandDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        isolated = patch.dict(os.environ, STELLAR_DATA_DIR=root.name)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.project = os.path.realpath(root.name)
        self.win = MainWindow()
        self.win._window_cwd = self.project
        self.win.local_presets = []
        self.win.presets = [{'name': 'Orchard', 'commands': ['echo apples']}]
        self.win._populate_presets()
        self.term = self.win.terminal

    def tearDown(self):
        self.win._force_closing = True
        self.win.close()
        self.win.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def groups(self, directory=None):
        from recent_commands import frequent_presets
        return frequent_presets(directory or self.project, self.win.local_presets, self.win.presets)

    def test_global_menu_palette_frequency_remove_and_project_isolation(self):
        from app_config import read_config
        from terminal_mouse import _QuickCommandMenu
        from i18n import t
        one = self.win.presets[0]
        alias = dict(one, name='Local orchard')
        two = {'name': 'Market', 'commands': ['echo pears']}
        self.win.local_presets = [alias, two]
        other = str(Path(self.project) / 'elsewhere')
        remember_local_command(other, one['name'], one['commands'])
        with patch.object(self.term, 'is_running', return_value=True), \
                patch.object(self.term, '_write_to_backend', return_value=True) as write:
            quick = _QuickCommandMenu(t('ctx.quick_commands'), self.term)
            self.term._populate_quick_command_presets(quick, self.win.presets, 'global')
            quick.actions()[0].trigger()
            self.assertEqual([g.count for g in self.groups()], [1])
            self.assertFalse(self.groups()[0].local)
            self.win._quick_command_entry(self.term, alias, self.project, '', lambda: True).run()
            self.win._quick_command_entry(self.term, two, self.project, '', lambda: True).run()
            self.assertEqual([g.count for g in self.groups()], [2, 1])
            self.assertEqual(len(list(self.win._quick_command_palette_entries())), 2)
            entry, = self.win.command_palette._rank('apples')
            self.assertEqual(entry.usage[0], 2)
            entry.run()
            menu = _FrequentCommandMenu(self.term)
            self.term._populate_recent_commands(menu)
            self.assertEqual([a.text() for a in menu.actions()[:-2]], ['Local orchard', 'Market'])
            menu.actions()[0].trigger()
            self.assertEqual(self.groups()[0].count, 4)
            self.assertEqual(write.call_count, 5)
            menu.actions()[0].defaultWidget().remove_button.click()
            self.assertEqual([g.preset for g in self.groups()], [two])
            self.assertEqual(self.groups(other)[0].count, 1)
            self.assertEqual(self.win.presets, [one])
            self.assertEqual(self.win.local_presets, [alias, two])
            self.assertNotIn('apples', json.dumps(read_config()['recent_local_commands']))

    def test_global_batch_refused_inserted_failed_or_stale_is_not_counted(self):
        self.win.presets[0]['commands'] = ['echo a', 'echo b']
        entry, = self.win._quick_command_palette_entries()
        with patch.object(self.term, 'is_running', return_value=True), \
                patch.object(self.term, '_write_to_backend', side_effect=[True, False]), \
                patch.object(self.win, '_insert_palette_preset') as insert:
            entry.insert()
            insert.assert_called_once()
            with patch('main_window.confirm_preset_run', return_value=False):
                entry.run()
            entry.run()
            stale, = self.win._quick_command_palette_entries()
            self.win._window_cwd = str(Path(self.project) / 'second')
            stale.run()
        self.assertFalse(self.groups())
        self.assertFalse(self.groups(self.win._window_cwd))

    def test_manual_start_only_counts_after_delivery(self):
        preset = self.win.presets[0]
        preset['commands'] = ['sh', 'echo red', 'echo green']
        term = self.term
        with patch.object(term, '_try_start_process'), patch.object(term, 'is_running', return_value=False):
            self.win.launch_initial_session(self.project)
            self.assertIsNone(term._preset_delivery)
            term.stop_process()
            with patch('main_window.confirm_preset_run', return_value=False):
                self.win.start_btn.click()
                self.assertIsNone(term._pending_process_start)
            self.win.start_btn.click()
            request = term._pending_process_start
            self.assertTrue(callable(term._preset_delivery))
            term._finish_process_start(request, False)
            self.assertFalse(self.groups())
            term.start_process(*term._failed_process_start)
            request = term._pending_process_start
        with patch.object(term, 'is_running', return_value=True), \
                patch.object(term, '_send_text_now', side_effect=[True, False]) as send:
            term._finish_process_start(request, True)
            QTest.qWait(1000)
            self.assertEqual(send.call_count, 2)
        self.assertFalse(self.groups())

    def test_real_shell_automatic_then_manual_start(self):
        from dialogs import get_default_shell
        shell = get_default_shell() if sys.platform == 'win32' else '/bin/sh'
        preset = self.win.presets[0]
        preset['commands'] = [shell, 'echo bloom > garden.txt']
        output = Path(self.project) / 'garden.txt'
        for manual in (False, True):
            try:
                if manual:
                    self.win.start_btn.click()
                else:
                    self.win.launch_initial_session(self.project)
                for _ in range(200):
                    QTest.qWait(20)
                    if output.exists() and output.stat().st_size:
                        break
                self.assertEqual(output.read_text().strip(), 'bloom')
                self.assertEqual([g.count for g in self.groups()], [1] if manual else [])
                output.unlink()
            finally:
                self.term.stop_process()

    def test_manual_shell_only_and_shortcut(self):
        self.win.presets[0]['commands'] = ['sh']
        with patch.object(self.term, '_try_start_process'):
            self.win.shortcut_actions['new_session'].trigger()
            self.assertFalse(self.groups())
            self.term._finish_process_start(self.term._pending_process_start, True)
        self.assertEqual([g.count for g in self.groups()], [1])

    def test_merged_actions_preserve_confirmation_from_either_scope(self):
        preset = self.win.presets[0]
        self.win.local_presets = [dict(preset)]
        preset['confirm_before_run'] = True
        remember_local_command(self.project, preset['name'], preset['commands'])
        entry, = self.win._quick_command_palette_entries()
        menu = _FrequentCommandMenu(self.term)
        self.term._populate_recent_commands(menu)
        with patch('main_window.confirm_preset_run', return_value=False) as confirm, \
                patch.object(self.term, '_execute_commands') as execute:
            entry.run()
            menu.actions()[0].trigger()
            self.assertEqual(confirm.call_count, 2)
            for call in confirm.call_args_list:
                self.assertIs(call.args[1]['confirm_before_run'], True)
            execute.assert_not_called()
        self.assertEqual(self.groups()[0].count, 1)
        self.assertNotIn('confirm_before_run', self.win.local_presets[0])

    def test_content_survives_rename_alias_removal_and_category_search(self):
        preset = self.win.presets[0]
        alias = dict(preset, name='Picnic', category='Harvest')
        self.win.local_presets = [alias]
        for item in (alias, preset):
            remember_local_command(self.project, item['name'], item['commands'])
        entry, = self.win.command_palette._rank('Harvest')
        self.assertEqual(entry.title, preset['name'])
        self.assertEqual(entry.usage[0], 2)
        self.win.local_presets.clear()
        preset['name'] = 'Cider'
        self.assertEqual(self.groups()[0].count, 2)
        preset['commands'] = ['echo grapes']
        self.assertFalse(self.groups())

    def test_old_alias_counts_migrate_once_on_preset_edit(self):
        from app_config import update_config
        from recent_commands import _preset_key, _directory_key, migrate_preset_history
        preset = self.win.presets[0]
        alias = dict(preset, name='Cider')
        other = str(Path(self.project) / 'other')
        counts = {_preset_key(p['name'], p['commands']): n for p, n in [(preset, 8), (alias, 2)]}
        update_config({'recent_local_commands': {_directory_key(d): counts for d in (self.project, other)}})
        for _ in range(2):
            migrate_preset_history([alias], self.project)
            migrate_preset_history([preset])
        preset['name'] = 'Fruit'
        self.assertEqual(self.groups()[0].count, 10)
        self.assertEqual(self.groups(other)[0].count, 8)
        remember_local_command(self.project, 'Fruit', preset['commands'])
        self.assertEqual(self.groups()[0].count, 11)

    def test_pin_count_hint_and_confirm_clear(self):
        from PyQt6.QtWidgets import QMessageBox
        from i18n import t
        one = self.win.presets[0]
        two = {'name': 'Bakery', 'commands': ['echo rye']}
        self.win.local_presets = [two, dict(one, name='Pie')]
        other = str(Path(self.project) / 'elsewhere')
        remember_local_command(other, one['name'], one['commands'])
        for p in [one, two, two]:
            remember_local_command(self.project, p['name'], p['commands'])
        menu = _FrequentCommandMenu(self.term)
        self.term._populate_recent_commands(menu)
        row = menu.actions()[1].defaultWidget()
        self.assertEqual(row.count_label.text(), t('ctx.frequent_count', count=1))
        for part in [t('ctx.local_quick_commands'), t('palette.quick_commands_global'), 'echo apples']:
            self.assertIn(part, row.command_label.toolTip())
        with patch.object(self.term, '_execute_commands') as execute:
            row.pin_button.click()
            self.assertTrue(self.groups()[0].pinned)
            self.assertEqual(self.groups()[0].count, 1)
            self.assertFalse(self.groups(other)[0].pinned)
            menu.actions()[0].defaultWidget().pin_button.click()
            self.assertEqual(self.groups()[0].count, 2)
            menu.actions()[1].defaultWidget().pin_button.click()
            self.assertEqual(menu.actions()[-1].text(), t('ctx.clear_frequent'))
            with patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Cancel):
                menu.actions()[-1].trigger()
                self.assertEqual(len(self.groups()), 2)
            with patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Yes):
                menu.actions()[-1].trigger()
            execute.assert_not_called()
        self.assertFalse(self.groups())
        self.assertEqual(self.groups(other)[0].count, 1)
        self.assertEqual(self.win.presets, [one])
        remember_local_command(self.project, one['name'], one['commands'])
        self.assertFalse(self.groups()[0].pinned)


    def test_two_windows_share_live_counts_and_clear(self):
        from recent_commands import clear_project_commands
        peer = MainWindow()
        try:
            peer._window_cwd = self.project
            peer.presets = [dict(self.win.presets[0], name='Fruit')]
            peer.local_presets = []
            for window in [self.win, peer] * 5:
                term = window.terminal
                with patch.object(term, 'is_running', return_value=True), \
                        patch.object(term, '_write_to_backend', return_value=True):
                    entry, = window._quick_command_palette_entries()
                    entry.run()
            for window in (self.win, peer):
                entry, = window._quick_command_palette_entries()
                self.assertEqual(entry.usage[0], 10)
            self.assertTrue(clear_project_commands(self.project))
            entry, = peer._quick_command_palette_entries()
            self.assertEqual(entry.usage, (0, 0))
        finally:
            peer._force_closing = True
            peer.close()
            peer.deleteLater()


class ProjectHistoryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.project = root.name
        env = patch.dict(os.environ, STELLAR_DATA_DIR=root.name)
        env.start()
        self.addCleanup(env.stop)

    def test_expire_only_unavailable_after_grace_period(self):
        from recent_commands import frequent_presets
        a, b = [{'name': k, 'commands': ['echo ' + k]} for k in ('Elm', 'Ash')]
        for p in [a, b]:
            remember_local_command(self.project, p['name'], p['commands'])

        def open_menu(day, presets):
            with patch('recent_commands.time.time', return_value=1700000000 + day * 86400):
                return frequent_presets(self.project, presets, maintain=True)

        open_menu(0, [a])
        self.assertEqual(len(open_menu(89, [a, b])), 2)
        open_menu(90, [a])
        open_menu(100, [a])
        self.assertEqual(len(frequent_presets(self.project, [a, b])), 2)
        open_menu(181, [a])
        self.assertEqual([g.preset for g in open_menu(182, [a, b])], [a])

    def test_pin_legacy_history_then_rename_and_forget(self):
        from app_config import update_config
        from recent_commands import _directory_key, _preset_key, pin_command, frequent_presets
        commands = ['echo fern']
        key = _preset_key('Leaf', commands)
        update_config({'recent_local_commands': {_directory_key(self.project): {key: 8}}})
        self.assertTrue(pin_command(self.project, commands, True, ['Leaf']))
        renamed = {'name': 'Garden', 'commands': commands}
        group, = frequent_presets(self.project, [renamed])
        self.assertTrue(group.pinned)
        self.assertEqual(group.count, 8)
        self.assertTrue(forget_local_command(self.project, 'Garden', commands))
        remember_local_command(self.project, 'Garden', commands)
        group, = frequent_presets(self.project, [renamed])
        self.assertFalse(group.pinned)
        self.assertEqual(group.count, 1)

    def test_simultaneous_writers_share_one_counter(self):
        from recent_commands import frequent_presets
        code = ("from recent_commands import remember_local_command as save; import sys; "
                "assert all(save(sys.argv[1], sys.argv[2], ['echo elm']) for _ in range(25))")
        jobs = [subprocess.Popen([sys.executable, '-c', code, self.project, str(i)],
                                 cwd=Path(__file__).resolve().parents[1]) for i in range(4)]
        self.assertEqual([job.wait(timeout=25) for job in jobs], [0] * 4)
        group, = frequent_presets(self.project, [{'name': 'Tree', 'commands': ['echo elm']}])
        self.assertEqual(group.count, 100)

    def test_large_project_ranking(self):
        from recent_commands import frequent_presets
        presets = [{'name': str(i), 'commands': ['echo ' + str(i)]} for i in range(5000)]
        for p in presets[-25:]:
            remember_local_command(self.project, p['name'], p['commands'])
        groups = frequent_presets(self.project, presets, maintain=True)
        self.assertEqual([g.preset for g in groups], presets[:-21:-1])
