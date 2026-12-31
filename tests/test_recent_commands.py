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
from PyQt6.QtWidgets import QApplication, QLabel, QMenu, QStyle, QToolButton, QWidgetAction
from main_window import MainWindow
from terminal_mouse import _FrequentCommandMenu
from recent_commands import forget_local_command, recent_local_presets, remember_local_command


class RecentLocalCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        # Background PTY work must not take a Windows cwd lock inside a
        # short-lived history fixture when it overrides STELLAR_DATA_DIR.
        from session_host import directory
        sessions = patch.dict(os.environ, STELLAR_SESSION_HOME=str(directory()))
        sessions.start()
        cls.addClassCleanup(sessions.stop)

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

    def test_stable_menu_thresholds_daily_rollover_and_expiry(self):
        from recent_commands import frequent_presets, clear_project_commands, restore_command
        from app_config import read_config
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, STELLAR_DATA_DIR=folder), \
                patch('recent_commands._today', return_value=100) as day:
            a, b = items = [dict(name=n, commands=['echo ' + n]) for n in ('Elm', 'Oak')]

            def order():
                return [g.preset for g in frequent_presets(folder, items, maintain=True, stable_menu=True)]

            def run(preset, count):
                for _ in range(count):
                    remember_local_command(folder, **preset)

            run(b, 20)
            run(a, 20)
            self.assertEqual(order(), [a, b])
            run(b, 3)
            day.return_value += 1
            self.assertEqual(order(), [a, b])  # 15% is too close
            run(b, 1)
            self.assertEqual(order(), [a, b])  # already evaluated today
            day.return_value += 1
            self.assertEqual(order(), [b, a])  # exactly 20%
            removed = []
            forget_local_command(folder, **b, removed=removed)
            self.assertEqual(order(), [a])
            self.assertTrue(restore_command(folder, removed[0]))
            self.assertEqual(order(), [b, a])
            day.return_value = 129
            run(a, 3)
            self.assertEqual(order(), [b, a])
            day.return_value = 130
            self.assertEqual(order(), [b, a])  # 3 vs 1, still fewer than 3 extra
            day.return_value = 131
            self.assertEqual(order(), [a, b])
            clear_project_commands(folder)
            for field in ('command_menu_order', 'command_days'):
                self.assertFalse(read_config().get(field))

    def test_stable_menu_recent_weight_and_cutoff(self):
        from recent_commands import frequent_presets
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, STELLAR_DATA_DIR=folder), \
                patch('recent_commands._today', return_value=100) as day:
            items = [dict(name=str(i), commands=['echo ' + str(i)]) for i in range(21)]

            def order():
                return [g.preset for g in frequent_presets(folder, items, maintain=True, stable_menu=True)]

            for p in items[:20]:
                remember_local_command(folder, **p)
            for _ in range(19):
                remember_local_command(folder, **items[0])
            self.assertEqual(order()[0], items[0])
            day.return_value += 8
            for _ in range(23):
                remember_local_command(folder, **items[-1])
            # 23 vs 20 is below 20% by count but passes with the recent-week bonus.
            self.assertEqual(order(), [items[-1], items[0], *items[19:1:-1]])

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
                    rows = [a.defaultWidget() for a in menu.actions() if isinstance(a, QWidgetAction)]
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
                    self.assertIn(t("ctx.pin_frequent"), menu.command_hint.text())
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
                            # The localized pin hint can itself exceed the width cap.
                            hint.setWordWrap(False)
                            natural = hint.sizeHint().width()
                            hint.setWordWrap(True)
                            self.assertEqual(hint.width(), min(natural, 520, screen.width() - 8))
                            self.assertGreaterEqual(hint.height(), hint.heightForWidth(hint.width()))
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
                        self.assertEqual(sum(isinstance(a, QWidgetAction) for a in menu.actions()), 4)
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
        # Cocoa can dismiss the first popup while activating a hidden owner.
        if self.app.platformName() == 'cocoa':
            self.win.show()
            self.win.activateWindow()
            self.assertTrue(QTest.qWaitForWindowActive(self.win))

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
                # The ordinary Windows host keeps live-terminals as its cwd
                # until it exits, even after removing its session key.
                from session_host import ManagedBackend
                import psutil
                backend = self.term._backend
                owner = (psutil.Process(backend.host_pid)
                         if isinstance(backend, ManagedBackend) and hasattr(backend, 'host_pid') else None)
                self.term.stop_process()
                if owner is not None:
                    owner.wait(timeout=10)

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
        self.assertIn(t('ctx.frequent_count', count=1), row.command_label.toolTip())
        self.assertEqual(row.findChildren(QLabel), [row.command_label])
        self.assertEqual(row.findChildren(QToolButton), [row.remove_button])
        self.assertTrue(row.remove_button.isHidden())
        for part in [t('ctx.local_quick_commands'), t('palette.quick_commands_global'), 'echo apples']:
            self.assertIn(part, row.command_label.toolTip())
        with patch.object(self.term, '_execute_commands') as execute:
            row.toggle_pin()
            self.assertTrue(self.groups()[0].pinned)
            self.assertEqual(self.groups()[0].count, 1)
            self.assertFalse(self.groups(other)[0].pinned)
            menu.actions()[0].defaultWidget().toggle_pin()
            self.assertEqual(self.groups()[0].count, 2)
            menu.actions()[1].defaultWidget().toggle_pin()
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


    def test_keyboard_pin_move_remove_undo_and_run(self):
        from i18n import t
        presets = self.win.presets
        presets.append({'name': 'River', 'commands': ['echo water']})
        self.win.local_presets = [dict(presets[0])]
        for preset in reversed(presets):
            remember_local_command(self.project, preset['name'], preset['commands'])
        menu = _FrequentCommandMenu(self.term)
        self.term._populate_recent_commands(menu)
        menu.popup(QPoint(90, 90))
        self.assertTrue(QTest.qWaitForWindowExposed(menu))
        for action in menu.actions()[:2]:
            row = action.defaultWidget()
            self.assertEqual(row.findChildren(QLabel), [row.command_label])
            self.assertEqual(row.command_label.text(), action.text())
            self.assertIn(t("palette.quick_commands_global"), row.command_label.toolTip())
        ctrl = Qt.KeyboardModifier.ControlModifier
        with patch.object(self.term, '_execute_commands') as send:
            menu.setActiveAction(menu.actions()[0])
            QTest.keyClick(menu, Qt.Key.Key_P, ctrl)
            self.assertTrue(self.groups()[0].pinned)
            QTest.keyClick(menu, Qt.Key.Key_Down)
            self.assertIs(menu.activeAction(), menu.actions()[1])
            QTest.keyClick(menu, Qt.Key.Key_P, ctrl)
            self.assertTrue(self.groups()[1].pinned)
            self.assertIs(menu.activeAction(), menu.actions()[1])
            QTest.keyClick(menu, Qt.Key.Key_Up, Qt.KeyboardModifier.ShiftModifier)
            self.assertTrue(menu.isVisible())
            self.assertEqual([g.preset['name'] for g in self.groups()], ['River', 'Orchard'])
            QTest.keyClick(menu, Qt.Key.Key_Delete)
            self.assertEqual(len(self.groups()), 1)
            self.assertIsNotNone(menu.undo_action)
            QTest.keyClick(menu, Qt.Key.Key_Z, ctrl)
            self.assertEqual([g.preset['name'] for g in self.groups()], ['River', 'Orchard'])
            self.assertTrue(self.groups()[0].pinned)
            self.assertIsNone(menu.undo_action)
            send.assert_not_called()
            menu.setActiveAction(menu.actions()[0])
            QTest.keyClick(menu, Qt.Key.Key_Return)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], ['echo water'])

    def test_failed_local_read_protects_expired_history_and_clear_stays_available(self):
        from app_config import read_config
        from i18n import t
        from recent_commands import frequent_presets, has_command_history
        from PyQt6.QtWidgets import QMessageBox
        local = {'name': 'Meadow', 'commands': ['echo grass']}
        remember_local_command(self.project, local['name'], local['commands'])
        file = self.win._get_local_commands_path()
        file.parent.mkdir(exist_ok=True)
        with patch('recent_commands.time.time', return_value=1700000000):
            frequent_presets(self.project, [], maintain=True)
        menu = _FrequentCommandMenu(self.term)
        for bad in ('{', '{"presets":false}', '{"presets":[{"commands":42}]}'):
            file.write_text(bad)
            self.win._load_local_commands()
            self.assertFalse(self.win._local_commands_valid)
            with patch('recent_commands.time.time', return_value=1800000000):
                self.term._populate_recent_commands(menu)
            self.assertTrue(has_command_history(read_config(), self.project))
            self.assertEqual(menu.actions()[-1].text(), t('ctx.clear_frequent'))
        file.write_text(json.dumps({'presets': [local]}))
        self.win._load_local_commands()
        self.assertTrue(self.win._local_commands_valid)
        self.term._populate_recent_commands(menu)
        self.assertEqual(self.groups()[0].count, 1)
        self.win.local_presets = []
        self.term._populate_recent_commands(menu)
        self.assertFalse(menu.actions()[0].isEnabled())
        with patch.object(QMessageBox, 'exec', return_value=QMessageBox.StandardButton.Yes):
            menu.actions()[-1].trigger()
        self.assertFalse(has_command_history(read_config(), self.project))

    def test_write_failure_reports_without_retrying_commands(self):
        from i18n import t
        with patch('app_config.atomic_write_json', return_value=False), \
                patch.object(self.term, 'is_running', return_value=True), \
                patch.object(self.term, '_write_to_backend', return_value=True) as write:
            entry, = self.win._quick_command_palette_entries()
            entry.run()
            write.assert_called_once()
            self.assertEqual(self.win.statusbar.currentMessage(), t('status.config_save_failed'))
            self.assertFalse(self.groups())


    def test_long_menu_pages_fit_and_controls_do_not_run_commands(self):
        from recent_commands import pin_command
        from PyQt6.QtCore import QRect
        items = [{'name': 'Meadow ' + str(i) * 60, 'commands': ['echo ' + str(i)]} for i in range(40)]
        self.win.presets = items
        for i, p in enumerate(items):
            remember_local_command(self.project, p['name'], p['commands'])
            if i < 20:
                pin_command(self.project, p['commands'], True, [p['name']])
        menu = _FrequentCommandMenu(self.term)
        with patch.object(type(menu.screen()), 'availableGeometry', return_value=QRect(0, 0, 800, 800)), \
                patch.object(self.term, '_execute_commands') as send:
            self.term._populate_recent_commands(menu)
            menu.popup(QPoint(30, 30))
            self.assertTrue(QTest.qWaitForWindowExposed(menu))
            visible = []
            for turn in range(20):
                self.assertTrue(menu.isVisible())
                for action in menu.actions():
                    if isinstance(action, QWidgetAction):
                        self.assertTrue(menu.rect().contains(menu.actionGeometry(action)))
                        visible.append(action.defaultWidget().commands[0])
                if not menu.next_page:
                    break
                if turn:
                    QTest.keyClick(menu, Qt.Key.Key_PageDown)
                else:
                    QTest.mouseClick(menu, Qt.MouseButton.LeftButton,
                                     pos=menu.actionGeometry(menu.next_page).center())
                self.app.processEvents()
            self.assertEqual(visible, [p['commands'][0] for p in items[:20] + items[:19:-1]])
            self.assertIsNotNone(menu.previous_page)
            last_page = menu.page
            menu.close()
            menu = _FrequentCommandMenu(self.term)
            self.term._populate_recent_commands(menu)
            self.assertEqual(menu.page, last_page)
            menu.popup(QPoint(30, 30))
            self.assertTrue(QTest.qWaitForWindowExposed(menu))
            QTest.keyClick(menu, Qt.Key.Key_PageUp)
            self.assertIsNotNone(menu.next_page)
            send.assert_not_called()
            menu.close()


    def test_right_click_pin_unpin_keeps_plain_rows(self):
        from i18n import t
        preset = self.win.presets[0]
        remember_local_command(self.project, **preset)
        with patch.object(self.term, '_execute_commands') as send:
            for pinned in (False, True):
                menu = _FrequentCommandMenu(self.term)
                self.term._populate_recent_commands(menu)
                menu.popup(QPoint(35, 35))
                self.assertTrue(QTest.qWaitForWindowExposed(menu))
                row = menu.actions()[0].defaultWidget()
                self.assertEqual(row.pinned, pinned)
                menu.clear_hover()
                self.assertEqual(row.findChildren(QLabel), [row.command_label])
                self.assertEqual(row.command_label.text(), preset['name'])
                self.assertEqual(row.findChildren(QToolButton), [row.remove_button])
                self.assertTrue(row.remove_button.isHidden())
                QTest.mouseClick(row.command_label, Qt.MouseButton.RightButton)
                self.assertTrue(QTest.qWaitForWindowExposed(menu.options))
                action = menu.options.actions()[-1]
                self.assertEqual(action.text(), t('ctx.unpin_frequent' if pinned else 'ctx.pin_frequent'))
                QTest.mouseClick(menu.options, Qt.MouseButton.LeftButton,
                                 pos=menu.options.actionGeometry(action).center())
                self.assertEqual(self.groups()[0].pinned, not pinned)
                self.assertEqual(self.groups()[0].count, 1)
                menu.close()
            send.assert_not_called()

    def test_secondary_click_copy_and_edit_never_run(self):
        from i18n import t
        preset = {'name': 'Library', 'commands': ['echo novel', 'echo atlas']}
        self.win.local_presets = [preset]
        remember_local_command(self.project, **preset)
        menu = _FrequentCommandMenu(self.term)
        self.term._populate_recent_commands(menu)
        menu.popup(QPoint(35, 35))
        self.assertTrue(QTest.qWaitForWindowExposed(menu))
        row = menu.actions()[0].defaultWidget()
        with patch.object(self.term, '_execute_commands') as send, \
                patch.object(self.win, '_edit_presets_dialog') as edit, \
                patch.object(QApplication, 'clipboard') as clipboard:
            QTest.mouseClick(row.command_label, Qt.MouseButton.RightButton)
            self.assertIsNotNone(menu.options)
            self.assertTrue(QTest.qWaitForWindowExposed(menu.options))
            copy, change, pin = menu.options.actions()
            self.assertEqual(pin.text(), t("ctx.pin_frequent"))
            self.assertEqual(change.text(), t('palette.edit_preset'))
            QTest.mouseClick(menu.options, Qt.MouseButton.LeftButton,
                             pos=menu.options.actionGeometry(copy).center())
            clipboard.return_value.setText.assert_called_once_with('echo novel\necho atlas')
            if not menu.isVisible():
                menu.popup(QPoint(35, 35))
                self.assertTrue(QTest.qWaitForWindowExposed(menu))
            menu.setActiveAction(menu.actions()[0])
            QTest.keyClick(menu, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(clipboard.return_value.setText.call_count, 2)
            QTest.mouseClick(row.command_label, Qt.MouseButton.RightButton)
            self.assertTrue(QTest.qWaitForWindowExposed(menu.options))
            QTest.mouseClick(menu.options, Qt.MouseButton.LeftButton,
                             pos=menu.options.actionGeometry(menu.options.actions()[1]).center())
            edit.assert_called_once_with(local=True, selected_row=0)
            send.assert_not_called()
            self.assertEqual(self.groups()[0].count, 1)
        menu.close()

    def test_open_menu_holds_positions_across_windows_until_reopened(self):
        from recent_commands import frequent_presets
        self.win.presets.append({'name': 'Cove', 'commands': ['echo coast']})
        first, second = self.win.presets
        menu = _FrequentCommandMenu(self.term)
        with patch('recent_commands._today', return_value=100) as day:
            for preset in (second, first):
                remember_local_command(self.project, **preset)
            self.term._populate_recent_commands(menu)
            menu.popup(QPoint(35, 35))
            self.assertTrue(QTest.qWaitForWindowExposed(menu))
            for _ in range(3):
                remember_local_command(self.project, **second)
            day.return_value += 1
            groups = frequent_presets(self.project, self.win.presets, maintain=True, stable_menu=True)
            self.assertEqual(groups[0].preset, second)
            QTest.qWait(370)
            self.assertEqual(menu.actions()[0].text(), first['name'])
            menu.close()
            self.term._populate_recent_commands(menu)
            self.assertEqual(menu.actions()[0].text(), second['name'])

    def test_open_menu_sync_preserves_selection_and_ignores_unrelated_writes(self):
        from recent_commands import pin_command, clear_project_commands
        self.win.presets.append({'name': 'Cove', 'commands': ['echo coast']})
        for preset in self.win.presets:
            remember_local_command(self.project, **preset)
        menu = _FrequentCommandMenu(self.term)
        self.term._populate_recent_commands(menu)
        menu.popup(QPoint(35, 35))
        self.assertTrue(QTest.qWaitForWindowExposed(menu))
        action = menu.actions()[0]
        menu.setActiveAction(action)
        pos = QCursor.pos()
        other = str(Path(self.project) / 'different')
        with patch.object(self.term, '_execute_commands') as send:
            remember_local_command(other, **self.win.presets[0])
            QTest.qWait(370)
            self.assertIs(menu.actions()[0], action)
            pin_command(self.project, ['echo apples'], True, ['Orchard'])
            QTest.qWait(370)
            self.assertTrue(menu.actions()[0].defaultWidget().pinned)
            self.assertEqual(menu.activeAction().text(), 'Cove')
            forget_local_command(self.project, **self.win.presets[0])
            QTest.qWait(370)
            self.assertEqual(menu.actions()[0].text(), 'Cove')
            self.assertEqual(pos, QCursor.pos())
            clear_project_commands(self.project)
            QTest.qWait(370)
            self.assertFalse(menu.actions()[0].isEnabled())
            self.assertIsNone(menu.activeAction())
            send.assert_not_called()
        menu.close()
        self.assertFalse(menu.sync_timer.isActive())

    def test_multi_undo_keyboard_and_invalid_feedback(self):
        from recent_commands import clear_project_commands
        from i18n import t
        self.win.presets.append({'name': 'Cove', 'commands': ['echo coast']})
        for preset in self.win.presets:
            remember_local_command(self.project, **preset)
        menu = _FrequentCommandMenu(self.term)
        self.term._populate_recent_commands(menu)
        menu.popup(QPoint(35, 35))
        self.assertTrue(QTest.qWaitForWindowExposed(menu))
        for _ in range(2):
            menu.actions()[0].defaultWidget().remove_button.click()
        self.assertFalse(self.groups())
        for n in [1, 2]:
            QTest.keyClick(menu, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(len(self.groups()), n)
        menu.actions()[0].defaultWidget().remove_button.click()
        clear_project_commands(self.project)
        QTest.keyClick(menu, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.win.statusbar.currentMessage(), t("ctx.undo_unavailable"))
        self.assertFalse(self.groups())
        menu.close()

    def test_tall_unbroken_tooltip_is_bounded_and_copy_is_exact(self):
        text = 'echo ' + 'leaf' * 4000
        preset = self.win.presets[0]
        preset['commands'] = [text]
        remember_local_command(self.project, **preset)
        menu = _FrequentCommandMenu(self.term)
        self.term._populate_recent_commands(menu)
        bounds = menu.screen().availableGeometry()
        menu.popup(bounds.bottomRight() - QPoint(10, 10))
        self.assertTrue(QTest.qWaitForWindowExposed(menu))
        row = menu.actions()[0].defaultWidget()
        label = row.command_label
        pointer = label.mapToGlobal(label.rect().center())
        with patch('terminal_mouse.QCursor.pos', return_value=pointer):
            menu.show_command_hint(label)
            hint = menu.command_hint
            self.assertTrue(bounds.contains(hint.geometry()))
            self.assertFalse(hint.geometry().contains(pointer))
            self.assertTrue(hint.text().endswith('…'))
            self.assertIn('Shift', hint.text())
        with patch.object(QApplication, 'clipboard') as clipboard:
            row.copy_command()
            clipboard.return_value.setText.assert_called_once_with(text)
        menu.close()


    def test_open_menu_refresh_does_not_retarget_a_new_session(self):
        from recent_commands import pin_command
        from i18n import t
        preset = self.win.presets[0]
        remember_local_command(self.project, **preset)
        menu = _FrequentCommandMenu(self.term)
        self.term._populate_recent_commands(menu)
        menu.popup(QPoint(30, 30))
        self.assertTrue(QTest.qWaitForWindowExposed(menu))
        with patch.object(self.term, '_execute_commands') as send, \
                patch.object(self.term, '_process_start_token', object()):
            pin_command(self.project, preset['commands'], True, [preset['name']])
            menu._sync()
            if menu.isVisible():
                menu.actions()[0].trigger()
            send.assert_not_called()
            self.assertEqual(self.win.statusbar.currentMessage(), t('palette.selection_changed'))
        menu.close()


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

    def test_twenty_pins_leave_twenty_ranked_slots_and_do_not_jump(self):
        from recent_commands import frequent_presets, pin_command, move_pin
        items = [{'name': str(i), 'commands': [f'echo {i}']} for i in range(44)]
        for i, p in enumerate(items):
            remember_local_command(self.project, p['name'], p['commands'])
            if i < 20:
                pin_command(self.project, p['commands'], True, [p['name']])
        for i in (9, 19, 20, 20):
            remember_local_command(self.project, items[i]['name'], items[i]['commands'])
        ranked = frequent_presets(self.project, items)
        self.assertEqual(len(ranked), 40)
        self.assertEqual([g.preset for g in ranked[:21]], items[:21])
        move_pin(self.project, items[1]['commands'], -1)
        self.assertEqual(frequent_presets(self.project, items)[0].preset, items[1])

    def test_restore_reconciles_concurrent_execution_and_respects_clear_and_expiry(self):
        from recent_commands import clear_project_commands, frequent_presets, restore_command
        commands = ['echo mint']
        presets = [{'name': 'Tea', 'commands': commands}]
        for mode in ['rerun', 'clear', 'expired', 'removed_again']:
            clear_project_commands(self.project)
            remember_local_command(self.project, 'Tea', commands)
            removed = []
            self.assertTrue(forget_local_command(self.project, 'Tea', commands, removed=removed))
            item, = removed
            if mode == 'clear':
                clear_project_commands(self.project)
            elif mode == 'expired':
                item.expires = 0
            else:
                remember_local_command(self.project, 'Tea', commands)
                if mode == 'removed_again':
                    forget_local_command(self.project, 'Tea', commands, removed=[])
            for _ in range(2):
                restore_command(self.project, item)
            self.assertEqual([g.count for g in frequent_presets(self.project, presets)],
                             [2] if mode == 'rerun' else [])

    def test_interrupted_publish_keeps_last_good_history_and_lock_recovers(self):
        from app_config import get_config_path
        from recent_commands import frequent_presets
        preset = {'name': 'Leaf', 'commands': ['echo leaf']}
        remember_local_command(self.project, preset['name'], preset['commands'])
        path = get_config_path()
        before = path.read_bytes()
        code = ("import file_persistence, os, sys; "
                "from recent_commands import clear_project_commands; "
                "file_persistence._replace_file = lambda *args: os._exit(42); "
                "clear_project_commands(sys.argv[1])")
        job = subprocess.run([sys.executable, '-c', code, self.project],
                             cwd=Path(__file__).resolve().parents[1], timeout=20)
        self.assertEqual(job.returncode, 42)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(remember_local_command(self.project, preset['name'], preset['commands']))
        self.assertEqual(frequent_presets(self.project, [preset])[0].count, 2)
        path.write_bytes(b'{"unfinished":')
        self.assertFalse(remember_local_command(self.project, preset['name'], preset['commands']))
        self.assertEqual(path.read_bytes(), b'{"unfinished":')

    def test_concurrent_pin_remove_clear_cannot_revive_history(self):
        from recent_commands import frequent_presets, restore_command
        other = str(Path(self.project) / 'other')
        commands = ['echo snow']
        preset = {'name': 'Cloud', 'commands': commands}
        remember_local_command(other, 'Cloud', commands)
        remember_local_command(self.project, 'Cloud', commands)
        removed = []
        forget_local_command(self.project, 'Cloud', commands, removed=removed)
        remember_local_command(self.project, 'Cloud', commands)
        code = """import sys
from recent_commands import pin_command, clear_project_commands, forget_local_command
d, op = sys.argv[1:]
for _ in range(15):
    if op == 'pin':
        ok = pin_command(d, ['echo snow'], True, ['Cloud'])
    elif op == 'forget':
        ok = forget_local_command(d, 'Cloud', ['echo snow'])
    else:
        ok = clear_project_commands(d)
    if not ok:
        sys.exit(1)
"""
        jobs = [subprocess.Popen([sys.executable, '-c', code, self.project, op],
                                 cwd=Path(__file__).resolve().parents[1]) for op in ('pin', 'forget', 'clear')]
        self.assertEqual([job.wait(timeout=25) for job in jobs], [0, 0, 0])
        restore_command(self.project, removed[0])
        self.assertFalse(frequent_presets(self.project, [preset]))
        self.assertEqual(frequent_presets(other, [preset])[0].count, 1)
        remember_local_command(self.project, 'Cloud', commands)
        group, = frequent_presets(self.project, [preset])
        self.assertEqual(group.count, 1)
        self.assertFalse(group.pinned)

    def test_incomplete_window_does_not_prune_saved_global_commands(self):
        from app_config import update_config
        from recent_commands import frequent_presets
        preset = {'name': 'Lake', 'commands': ['echo blue']}
        remember_local_command(self.project, preset['name'], preset['commands'])
        with patch('recent_commands.time.time', return_value=1700000000):
            frequent_presets(self.project, [], maintain=True)
        for value in ('invalid', [preset]):
            update_config({'presets': value})
            with patch('recent_commands.time.time', return_value=1800000000):
                frequent_presets(self.project, [], maintain=True)
            self.assertEqual(frequent_presets(self.project, [], [preset])[0].count, 1)

    def test_ten_removals_restore_original_order_counts_and_pins(self):
        from app_config import read_config
        from recent_commands import (latest_removal, remember_removal, restore_command,
                                     frequent_presets, pin_command)
        items = [{'name': str(i), 'commands': [f'echo {i}']} for i in range(11)]
        stack = []
        for i, item in enumerate(items):
            for _ in range(2):
                remember_local_command(self.project, **item)
            if i < 5:
                pin_command(self.project, item['commands'], True, [item['name']])
        for item in items:
            removed = []
            forget_local_command(self.project, **item, removed=removed)
            remember_removal(stack, removed[0])
        self.assertEqual(len(stack), 10)
        for item in reversed(stack):
            self.assertIs(item, latest_removal(stack, read_config(), self.project))
            self.assertTrue(restore_command(self.project, item))
            self.assertFalse(restore_command(self.project, item))
        self.assertIsNone(latest_removal(stack, read_config(), self.project))
        ranked = frequent_presets(self.project, items)
        self.assertEqual([g.preset for g in ranked], items[1:5] + items[:4:-1])
        self.assertTrue(all(g.count == 2 for g in ranked))

    def test_independent_undo_and_write_retry(self):
        from recent_commands import restore_command, frequent_presets
        items = [{'name': k, 'commands': ['echo ' + k]} for k in ('Opal', 'Amber')]
        pending = []
        for p in items:
            remember_local_command(self.project, **p)
            forget_local_command(self.project, **p, removed=pending)
        with patch('app_config.atomic_write_json', return_value=False):
            self.assertFalse(restore_command(self.project, pending[0]))
        for item in pending:
            self.assertTrue(restore_command(self.project, item))
        self.assertEqual(len(frequent_presets(self.project, items)), 2)

    def test_independent_windows_restore_rank_in_every_order(self):
        from itertools import permutations
        from recent_commands import (clear_project_commands, frequent_presets,
                                     pin_command, restore_command)
        items = [{'name': k, 'commands': ['echo ' + k]} for k in ('Elm', 'Ash', 'Yew', 'Oak')]
        for order in permutations(range(3)):
            clear_project_commands(self.project)
            for p in items:
                remember_local_command(self.project, **p)
                pin_command(self.project, p['commands'], True, [p['name']])
            removed = []
            for p in items[:3]:
                forget_local_command(self.project, **p, removed=removed)
            for index in order:
                self.assertTrue(restore_command(self.project, removed[index]))
            groups = frequent_presets(self.project, items)
            self.assertEqual([g.preset for g in groups], items)
            self.assertEqual([g.last for g in groups], [1, 2, 3, 4])

    def test_rerun_during_removals_keeps_recency_and_explicit_pin_changes(self):
        from itertools import permutations
        from recent_commands import (clear_project_commands, frequent_presets,
                                     pin_command, restore_command)
        items = [{'name': k, 'commands': ['echo ' + k]} for k in ('Birch', 'Pine', 'Fir')]
        for order in permutations(range(2)):
            clear_project_commands(self.project)
            for p in items:
                remember_local_command(self.project, **p)
                pin_command(self.project, p['commands'], True, [p['name']])
            removed = []
            for p in items[:2]:
                forget_local_command(self.project, **p, removed=removed)
            first = items[0]
            remember_local_command(self.project, **first)
            for value in (True, False):
                pin_command(self.project, first['commands'], value, [first['name']])
            for index in order:
                self.assertTrue(restore_command(self.project, removed[index]))
            groups = frequent_presets(self.project, items)
            self.assertEqual([g.preset for g in groups], items[1:] + items[:1])
            self.assertEqual([g.pinned for g in groups], [True, True, False])
            self.assertEqual([g.usage for g in groups], [(1, 1), (1, 2), (2, 3)])

    def test_expired_reservation_does_not_shift_a_newer_removal(self):
        from recent_commands import frequent_presets, pin_command, restore_command
        items = [{'name': k, 'commands': ['echo ' + k]} for k in ('Fern', 'Yew', 'Mint', 'Oak')]
        removed = []
        for p in items:
            remember_local_command(self.project, **p)
            pin_command(self.project, p['commands'], True, [p['name']])
        for index, seconds in [(0, 0), (1, 58), (3, 61)]:
            with patch('recent_commands.time.time', return_value=1800000000 + seconds):
                forget_local_command(self.project, **items[index], removed=removed)
        for item in removed[1:]:
            self.assertTrue(restore_command(self.project, item))
        groups = frequent_presets(self.project, items)
        self.assertEqual([g.preset for g in groups], items[1:])
        self.assertEqual([g.last for g in groups], [1, 2, 3])

    def test_pending_undo_survives_alias_migration_and_history_cleanup(self):
        from app_config import update_config
        from recent_commands import (_directory_key, _preset_key, frequent_presets,
                                     migrate_preset_history, restore_command)
        items = [{'name': k, 'commands': ['echo ' + k]} for k in ('Petal', 'Leaf', 'Stem', 'Root')]
        alias = dict(items[0], name='Bloom')
        stored = {_preset_key(**p): 1 for p in [*items[:2], alias, *items[2:]]}
        update_config({'recent_local_commands': {_directory_key(self.project): stored}})
        removed = []
        forget_local_command(self.project, **items[2], removed=removed)
        migrate_preset_history([*items, alias], self.project)
        with patch('recent_commands.time.time', return_value=1700000000):
            frequent_presets(self.project, [items[0], items[3]], maintain=True)
        with patch('recent_commands.time.time', return_value=1800000000):
            frequent_presets(self.project, [items[0], items[3]], maintain=True)
        self.assertTrue(restore_command(self.project, removed[0]))
        groups = frequent_presets(self.project, items)
        self.assertEqual([g.preset for g in groups], [items[0], items[3], items[2]])
