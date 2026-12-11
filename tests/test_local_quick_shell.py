"""Local command menus contain user presets; new terminals choose their own shell."""
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt6.QtGui import QAction, QContextMenuEvent, QCursor, QInputMethodEvent, QMouseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMenu
from terminal_mouse import _CommandCategoryCascade, _CommandCategoryMenu, _QuickCommandMenu
from terminal_widget import TerminalWidget


class TestLocalQuickShell(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.w = TerminalWidget()
        self.w._execute_commands = Mock()
        self.menu = QMenu(self.w)

    def tearDown(self):
        self.w.cleanup()
        self.w.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_pointer_alone_switches_context_submenus_and_closes_on_plain_action(self):
        from i18n import t

        self.w.quick_commands_provider = self.w.local_quick_commands_provider = (
            lambda: [{'name': 'Probe', 'commands': ['echo probe']}])
        self.w.resize(600, 400)
        self.w.show()
        self.w.activateWindow()
        QTest.qWait(150)
        pointer = Mock()
        pointer.pos.return_value = QCursor.pos()

        bounds = self.w.windowHandle().screen().availableGeometry()

        def browse(menu, pos):
            menu.popup(pos)
            QTest.qWait(100)
            actions = {a.text(): a for a in menu.actions()}
            children = [actions[t(key)].menu() for key in (
                'ctx.quick_commands', 'ctx.recent_commands', 'ctx.local_quick_commands')]
            try:
                for child in [*children, children[1]]:
                    point = menu.actionGeometry(child.menuAction()).center()
                    pointer.pos.return_value = menu.mapToGlobal(point)
                    QTest.mouseMove(menu.windowHandle(), point - QPoint(12, 0))
                    QTest.mouseMove(menu.windowHandle(), point)
                    QTest.qWait(400)
                    self.assertEqual([c.title() for c in children if c.isVisible()], [child.title()],
                                     child.title())
                    self.assertEqual(child.x() > menu.x(), pos.x() == bounds.left() + 8)
                    pointer.pos.return_value = child.mapToGlobal(child.rect().center())
                    QTest.qWait(150)
                    self.assertTrue(child.isVisible())
                QTest.keyClick(child, Qt.Key.Key_Escape)
                QTest.qWait(120)
                self.assertTrue(menu.isVisible())
                self.assertFalse(child.isVisible())
                QTest.keyClick(menu, Qt.Key.Key_Down)
                QTest.keyClick(menu, Qt.Key.Key_Right)
                QTest.qWait(150)
                self.assertTrue(children[2].isVisible())
                point = menu.actionGeometry(actions[t('ctx.open_current_dir')]).center()
                pointer.pos.return_value = menu.mapToGlobal(point)
                QTest.mouseMove(menu.windowHandle(), point)
                QTest.qWait(400)
                self.assertFalse(any(c.isVisible() for c in children))
                self.w._execute_commands.assert_not_called()
            finally:
                menu.close()

        # QTest supplies synthetic mouse events. Feed the same coordinates to
        # the polling fallback regardless of the desktop user's physical mouse.
        self.w._show_recent_local_commands = True
        with patch.object(QMenu, 'exec', browse), patch('terminal_mouse.QCursor', pointer):
            for x in (bounds.left() + 8, bounds.right() - 8):
                with self.subTest(x=x):
                    self.w._show_terminal_menu(QPoint(x, bounds.top() + 40), self.w)

    def test_recent_menu_visibility_is_opt_in_and_persists(self):
        from i18n import t

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, STELLAR_DATA_DIR=folder):
            for expected in (False, True, False):
                def inspect(menu, pos):
                    actions = {a.text(): a for a in menu.actions()}
                    self.assertEqual(t('ctx.recent_commands') in actions, expected)
                    if expected:
                        order = menu.actions()
                        local_index = order.index(actions[t('ctx.local_quick_commands')])
                        self.assertEqual(order.index(actions[t('ctx.recent_commands')]), local_index - 1)
                    local = actions[t('ctx.local_quick_commands')].menu()
                    local.aboutToShow.emit()
                    toggle = next(a for a in local.actions() if a.text() == t('ctx.show_recent_commands'))
                    self.assertTrue(toggle.isCheckable())
                    self.assertEqual(toggle.isChecked(), expected)
                    toggle.trigger()

                with patch.object(QMenu, 'exec', inspect):
                    self.w._show_terminal_menu(QPoint(), self.w)

    def test_recent_toggle_with_long_list_and_search_across_windows(self):
        from i18n import t

        presets = [{'name': f'Preset {i}', 'commands': ['echo ok']} for i in range(100)]
        other = TerminalWidget()
        try:
            with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, STELLAR_DATA_DIR=folder):
                for widget, expected in ((self.w, False), (other, False), (self.w, True), (other, True)):
                    widget.local_quick_commands_provider = lambda: presets
                    widget._quick_command_search = {'local': True}
                    widget.show()
                    widget.activateWindow()
                    self.assertTrue(QTest.qWaitForWindowActive(widget))

                    def browse(menu, pos):
                        actions = {a.text(): a for a in menu.actions()}
                        self.assertEqual(t('ctx.recent_commands') in actions, expected)
                        menu.popup(pos)
                        local = actions[t('ctx.local_quick_commands')].menu()
                        menu.setActiveAction(local.menuAction())
                        QTest.keyClick(menu, Qt.Key.Key_Right)
                        try:
                            self.assertTrue(QTest.qWaitForWindowExposed(local))
                            self.assertTrue(local.search_box.isVisible())
                            toggle = next(a for a in local.footer_actions if a.text() == t('ctx.show_recent_commands'))
                            self.assertEqual(toggle.isChecked(), expected)
                            point = local.actionGeometry(toggle).center()
                            self.assertIs(local.actionAt(point), toggle)
                            if expected:
                                QTest.mouseClick(local, Qt.MouseButton.LeftButton, pos=point)
                            else:
                                local.setActiveAction(toggle)
                                QTest.keyClick(local, Qt.Key.Key_Space)
                            self.assertEqual(toggle.isChecked(), not expected)
                            self.assertEqual(local.search_box.text(), '')
                        finally:
                            menu.close()

                    with patch.object(QMenu, 'exec', browse):
                        widget._show_terminal_menu(QPoint(80, 80), widget)
                    widget.hide()
        finally:
            other.cleanup()
            other.deleteLater()

    def test_platform_shells(self):
        from dialogs import get_terminal_shell
        cases = [
            ('darwin', '/bin/zsh', {'zsh'}, 'zsh'),
            ('linux', '/bin/bash', {'bash'}, 'bash'),
            ('linux', '/missing/shell', {'bash'}, 'bash'),
            ('linux', '', set(), 'sh'),
            ('win32', '', {'pwsh.exe', 'powershell.exe'}, 'pwsh.exe'),
            ('win32', '', {'powershell.exe'}, 'powershell.exe'),
            ('win32', '', {'cmd.exe'}, 'cmd.exe'),
        ]
        for platform, login_shell, available, expected in cases:
            with self.subTest(platform=platform, available=available):
                with patch('dialogs.sys.platform', platform), \
                     patch.dict(os.environ, {'SHELL': login_shell}), \
                     patch('dialogs.shutil.which',
                           side_effect=lambda name: name if name in available else None):
                    self.assertEqual(get_terminal_shell(), expected)

    def test_empty_project_has_no_injected_shell_or_separator(self):
        for provider in (None, lambda: []):
            with self.subTest(provider=provider):
                self.menu.clear()
                self.w.local_quick_commands_provider = provider
                self.w._populate_local_commands_menu(self.menu)
                self.assertEqual(self.menu.actions(), [])

    def test_project_commands_remain_separate_and_unchanged(self):
        presets = [{'name': 'Project command', 'commands': ['echo one', 'echo two']}]
        self.w.local_quick_commands_provider = lambda: presets
        self.w._populate_local_commands_menu(self.menu)
        actions = [a for a in self.menu.actions() if not a.isSeparator()]
        self.assertEqual([a.text() for a in actions], ['Project command'])
        actions[0].trigger()
        self.w._execute_commands.assert_called_once_with(['echo one', 'echo two'])
        self.assertEqual(presets, [
            {'name': 'Project command', 'commands': ['echo one', 'echo two']}])

    def test_user_can_keep_an_explicit_shell_preset(self):
        # Exercise the existing command execution path without starting a real shell.
        del self.w._execute_commands
        self.w._backend = Mock(is_running=True)
        self.w._write_to_backend = Mock(return_value=True)
        self.w.local_quick_commands_provider = lambda: [
            {'name': 'My PowerShell', 'commands': ['powershell.exe']}]
        self.w._populate_local_commands_menu(self.menu)
        self.menu.actions()[0].trigger()
        self.w._write_to_backend.assert_called_once_with(b'powershell.exe\r')
        self.w._backend = None

    def test_filter_matches_command_body_and_runs_keyboard_selection(self):
        self.w.show()
        self.w.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.w))
        submenu = _QuickCommandMenu('Local commands', self.menu)
        self.menu.addMenu(submenu)
        self.w.local_quick_commands_provider = lambda: [
            {'name': 'One', 'commands': ['git status']},
            {'name': '二号', 'commands': ['git diff']},
            {'name': 'Other', 'commands': ['echo hello']}]
        self.w._populate_local_commands_menu(submenu)
        submenu.addAction('Manage')
        self.w._fit_quick_command_menu(submenu, QPoint(30, 30))
        self.menu.popup(QPoint(30, 30))
        submenu.popup(QPoint(30 + self.menu.width(), 30))
        self.app.processEvents()
        submenu.search_toggle.trigger()
        search = submenu.search_box
        QTest.keyClicks(submenu, 'xyz')
        self.assertEqual(search.text(), 'xyz')
        self.assertTrue(submenu.isVisible())
        QTest.keyClick(search, Qt.Key.Key_Return)
        self.w._execute_commands.assert_not_called()
        self.assertTrue(submenu.isVisible())
        search.setText('二号')
        self.assertEqual(submenu.command_list.item(0).text(), '二号')
        search.clear()
        QTest.keyClicks(search, 'GIT')
        listing = submenu.command_list
        self.assertEqual([listing.item(i).text() for i in range(listing.count())], ['二号', 'One'])
        QTest.keyClick(search, Qt.Key.Key_Down)
        QTest.keyClick(search, Qt.Key.Key_Return)
        self.w._execute_commands.assert_called_once_with(['git status'])
        self.assertFalse(submenu.isVisible())

    def _open_project_menu_with_keyboard(self, presets=None):
        self.w.show()
        self.w.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.w))
        if presets is None:
            presets = [{'name': 'Other', 'commands': ['echo other']},
                       {'name': '中文', 'commands': ['echo selected']}]
        self.w.local_quick_commands_provider = lambda: presets
        self.w._quick_command_search = {'local': True}
        self.w._add_quick_command_menu(
            self.menu, QPoint(30, 30), 'ctx.local_quick_commands',
            self.w._populate_local_commands_menu, self.w.add_local_command_requested,
            self.w.manage_local_presets_requested, 'ctx.manage_local_presets')
        self.menu.popup(QPoint(30, 30))
        action = self.menu.actions()[0]
        if self.app.platformName() == 'xcb':
            # X11 needs the root to be mapped before handing the popup grab
            # over to a keyboard-opened submenu.
            self.assertTrue(QTest.qWaitForWindowExposed(self.menu))
            self._move_to_menu_point(self.menu, self.menu.actionGeometry(action).center())
        self.menu.setActiveAction(action)
        QTest.keyClick(self.menu, Qt.Key.Key_Right)
        self.app.processEvents()
        if self.app.platformName() == 'xcb':
            for _ in range(60):
                if self.app.activePopupWidget() is action.menu():
                    break
                QTest.qWait(10)
            self.assertIs(self.app.activePopupWidget(), action.menu())
        self.assertIs(self.app.focusWidget(), action.menu().search_box)
        return action.menu()

    def _move_to_menu_point(self, menu, point):
        if self.app.platformName() == 'xcb':
            # Synchronize the X11 pointer with QTest's injected coordinates.
            QCursor.setPos(menu.mapToGlobal(point))
            QTest.qWait(25)
        QTest.mouseMove(menu.windowHandle(), point)
        self.app.processEvents()

    def test_local_categories_open_a_submenu_and_search_across_groups(self):
        menu = self._open_project_menu_with_keyboard([
            {'name': 'Overview', 'commands': ['echo overview'], 'category': 'Orchard', 'pinned': True},
            {'name': 'Notes', 'commands': ['echo notes']},
            {'name': 'Inspect apples', 'commands': ['echo cultivar'], 'category': 'Orchard'},
            {'name': 'Inspect herbs', 'commands': ['echo basil'], 'category': 'Greenhouse'},
        ])
        listing = menu.command_list

        def labels():
            return [listing.item(i).text() for i in range(listing.count())]

        self.assertEqual(labels(), ['★  Overview', 'Notes', 'Orchard', 'Greenhouse'])
        QTest.keyClick(menu.search_box, Qt.Key.Key_Down)
        QTest.keyClick(menu.search_box, Qt.Key.Key_Down)
        QTest.keyClick(menu.search_box, Qt.Key.Key_Right)
        child = self.app.activePopupWidget()
        self.assertIsInstance(child, _CommandCategoryMenu)
        self.assertTrue(menu.isVisible())
        self.assertEqual(child.command_list.item(0).text(), 'Inspect apples')
        self.assertEqual(labels()[2:], ['Orchard', 'Greenhouse'])
        self.w._execute_commands.assert_not_called()
        QTest.keyClick(child.command_list, Qt.Key.Key_Left)
        if self.app.platformName() == 'xcb':
            self.app.processEvents()
        self.assertIs(self.app.activePopupWidget(), menu)
        self.assertIs(self.app.focusWidget(), menu.search_box)
        QTest.keyClicks(menu.search_box, 'Greenhouse')
        self.assertEqual(labels(), ['Inspect herbs  ·  Greenhouse'])
        menu.search_box.setText('cultivar')
        self.assertEqual(labels(), ['Inspect apples  ·  Orchard'])
        menu.search_box.setText('Inspect apples')
        QTest.keyClick(menu.search_box, Qt.Key.Key_Return)
        self.assertFalse(menu.isVisible())
        self.w._execute_commands.assert_called_once_with(['echo cultivar'])

    def test_local_categories_run_a_nested_command_with_search_hidden(self):
        menu = self._open_project_menu_with_keyboard([
            {'name': 'Inspect apples', 'commands': ['echo apples'], 'category': 'Orchard'},
            {'name': 'Inspect pears', 'commands': ['echo pears'], 'category': 'Orchard'},
        ])
        menu.search_toggle.trigger()
        listing = menu.command_list
        header = listing.visualItemRect(listing.item(0)).center()
        QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton, pos=header)
        self.assertTrue(menu.isVisible())
        self.assertFalse(menu.search_box.isVisible())
        self.w._execute_commands.assert_not_called()
        child = self.app.activePopupWidget()
        self.assertIsInstance(child, _CommandCategoryMenu)
        QTest.keyClick(child.command_list, Qt.Key.Key_Down)
        QTest.keyClick(child.command_list, Qt.Key.Key_Down)
        QTest.keyClick(child.command_list, Qt.Key.Key_Return)
        self.assertFalse(menu.isVisible())
        self.assertFalse(self.menu.isVisible())
        self.w._execute_commands.assert_called_once_with(['echo pears'])

    def test_large_category_keeps_the_footer_and_last_command_reachable(self):
        presets = [{'name': f'Seed packet {i:03}', 'commands': [f'echo packet-{i}'],
                    'category': 'Seed library'} for i in range(120)]
        menu = self._open_project_menu_with_keyboard(presets)
        listing = menu.command_list
        self.assertEqual(listing.count(), 1)
        self.app.processEvents()
        menu.move(menu.x(), menu.popup_bounds.bottom() - menu.height() + 1)
        parent_geometry = menu.geometry()
        QTest.keyClick(menu.search_box, Qt.Key.Key_Return)
        child = self.app.activePopupWidget()
        self.assertIsInstance(child, _CommandCategoryMenu)
        self.assertEqual(menu.geometry(), parent_geometry)
        self.assertEqual(listing.count(), 1)
        child_list = child.command_list
        self.assertEqual(child_list.count(), 120)
        self.assertEqual(child_list.geometry(), child.actionGeometry(child.command_list_action))
        self.assertGreater(child_list.verticalScrollBar().maximum(), 0)
        self.assertLessEqual(child.geometry().bottom(), menu.popup_bounds.bottom())
        for action in menu.footer_actions:
            self.assertTrue(menu.rect().contains(menu.actionGeometry(action)))

        child_list.scrollToBottom()
        self.app.processEvents()
        last = child_list.visualItemRect(child_list.item(119)).center()
        self.assertTrue(child_list.viewport().rect().contains(last))
        self.w._execute_commands.assert_not_called()
        QTest.mouseClick(child_list.viewport(), Qt.MouseButton.LeftButton, pos=last)
        self.w._execute_commands.assert_called_once_with(['echo packet-119'])

    def test_hover_opens_category_on_either_side_and_switches_without_executing(self):
        from i18n import t

        self.w.local_quick_commands_provider = lambda: [
            {'name': 'Review stock', 'commands': ['echo stock']},
            {'name': 'Inspect crates', 'commands': ['echo crates'], 'category': 'Warehouse'},
            {'name': 'Label crates', 'commands': ['echo labels'], 'category': 'Warehouse'},
            {'name': 'Inspect seeds', 'commands': ['echo seeds'], 'category': 'Greenhouse'},
        ]
        self.w.resize(600, 400)
        self.w.show()
        self.w.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.w))
        bounds = self.w.windowHandle().screen().availableGeometry()
        pointer = Mock()
        pointer.pos.return_value = QCursor.pos()

        def browse(root, pos):
            root.popup(pos)
            local = next(a for a in root.actions() if a.text() == t('ctx.local_quick_commands'))
            menu = local.menu()
            try:
                def hover_local_menu():
                    pointer.pos.return_value = root.mapToGlobal(root.actionGeometry(local).center())
                    QTest.qWait(450)
                    self.assertTrue(menu.isVisible())
                    return menu.command_list

                listing = hover_local_menu()

                def hover_row(row):
                    center = listing.visualItemRect(listing.item(row)).center()
                    for offset in range(-60, 61, 20):
                        point = center + QPoint(offset, 0)
                        pointer.pos.return_value = listing.viewport().mapToGlobal(point)
                        popup = self.app.activePopupWidget()
                        QTest.mouseMove(popup.windowHandle(), popup.mapFromGlobal(pointer.pos.return_value))
                        QTest.qWait(20)
                    self.assertEqual(listing.currentRow(), row)
                    popup = self.app.activePopupWidget()
                    self.assertIsInstance(popup, _CommandCategoryMenu)
                    return popup

                child = hover_row(1)
                self.assertEqual(child.x() > menu.x(), pos.x() == bounds.left() + 8)
                self.assertTrue(bounds.contains(child.geometry()))
                # Cocoa can deliver a queued move from a different row as
                # the new popup takes the mouse grab. The cursor has not moved.
                stale = listing.visualItemRect(listing.item(0)).center()
                stale_global = listing.viewport().mapToGlobal(stale)
                self.app.sendEvent(child, QMouseEvent(
                    QEvent.Type.MouseMove, QPointF(child.mapFromGlobal(stale_global)),
                    QPointF(stale_global), Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier))
                self.assertEqual(listing.currentRow(), 1)
                QTest.qWait(200)
                self.assertIs(self.app.activePopupWidget(), child)
                # Also cover a pointer return just before a scheduled close.
                cascade = menu.findChild(_CommandCategoryCascade)
                cascade.track_pointer(stale_global)
                self.assertTrue(cascade.switch_timer.isActive())
                cascade.switch_timer.stop()
                cascade.switch_category()
                self.assertIs(self.app.activePopupWidget(), child)
                self.assertEqual(listing.currentRow(), 1)
                child_list = child.command_list
                for row in (0, 1, 0, 1):
                    point = child_list.visualItemRect(child_list.item(row)).center()
                    pointer.pos.return_value = child_list.viewport().mapToGlobal(point)
                    QTest.mouseMove(child.windowHandle(), child.mapFromGlobal(pointer.pos.return_value))
                    self.assertEqual(child_list.currentRow(), row)
                self.assertIs(self.app.activePopupWidget(), child)
                # A popup grab may deliver no mouse event to the parent list.
                parent_point = listing.visualItemRect(listing.item(0)).center()
                child_point = pointer.pos.return_value
                pointer.pos.return_value = listing.viewport().mapToGlobal(parent_point)
                for _ in range(20):
                    if listing.currentRow() == 0:
                        break
                    QTest.qWait(5)
                self.assertEqual(listing.currentRow(), 0)
                self.assertIs(self.app.activePopupWidget(), child)
                pointer.pos.return_value = child_point
                for _ in range(20):
                    if listing.currentRow() == 1:
                        break
                    QTest.qWait(5)
                self.assertEqual(listing.currentRow(), 1)
                child = hover_row(2)
                self.assertEqual(child.command_list.item(0).text(), 'Inspect seeds')
                last = listing.visualItemRect(listing.item(2))
                separator_point = listing.viewport().mapToGlobal(last.bottomLeft() + QPoint(20, 2))
                self.assertIsNone(listing.item_at_pointer(separator_point))
                pointer.pos.return_value = separator_point
                QTest.qWait(200)
                self.assertIs(self.app.activePopupWidget(), child)

                footer = menu.actionGeometry(menu.footer_actions[0]).center()
                pointer.pos.return_value = menu.mapToGlobal(footer)
                QTest.qWait(200)
                self.assertIs(self.app.activePopupWidget(), menu)

                center = listing.viewport().mapToGlobal(last.center())
                for point in (center, separator_point):
                    pointer.pos.return_value = point
                    QTest.mouseMove(menu.windowHandle(), menu.mapFromGlobal(point))
                    QTest.qWait(10)
                QTest.qWait(200)
                child = self.app.activePopupWidget()
                self.assertIsInstance(child, _CommandCategoryMenu)
                self.assertEqual(child.command_list.item(0).text(), 'Inspect seeds')
                action = next(a for a in root.actions() if a.text() == t('ctx.open_current_dir'))
                pointer.pos.return_value = root.mapToGlobal(root.actionGeometry(action).center())
                QTest.qWait(400)
                self.assertTrue(root.isVisible())
                self.assertFalse(menu.isVisible())
                self.assertIs(self.app.activePopupWidget(), root)
                hover_local_menu()
                child = hover_row(2)
                QTest.keyClick(child.command_list, Qt.Key.Key_Escape)
                self.assertIs(self.app.activePopupWidget(), menu)
                self.w._execute_commands.assert_not_called()
            finally:
                root.close()

        with patch.object(QMenu, 'exec', browse), patch('terminal_mouse.QCursor', pointer):
            for x in (bounds.left() + 8, bounds.right() - 8):
                with self.subTest(x=x):
                    self.w._show_terminal_menu(QPoint(x, bounds.top() + 40), self.w)

    def test_hover_moves_selection_and_keyboard_uses_highlighted_command(self):
        menu = self._open_project_menu_with_keyboard()
        listing = menu.command_list
        self.assertTrue(QTest.qWaitForWindowExposed(menu))
        for row in (0, 1):
            point = listing.visualItemRect(listing.item(row)).center()
            self._move_to_menu_point(menu, listing.viewport().mapTo(menu, point))
        for action in menu.footer_actions:
            self._move_to_menu_point(menu, menu.actionGeometry(action).center())
            self.assertIs(menu.activeAction(), action)
            self.assertEqual(listing.selectedItems(), [])
        self._move_to_menu_point(menu, listing.viewport().mapTo(menu, point))
        self.assertNotIn(menu.activeAction(), menu.footer_actions)
        self.assertEqual(listing.selectedItems(), [listing.item(1)])
        self.w._execute_commands.assert_not_called()
        QTest.keyClick(menu.search_box, Qt.Key.Key_Up)
        self.assertEqual(listing.selectedItems(), [listing.item(0)])
        QTest.keyClick(menu.search_box, Qt.Key.Key_Return)
        self.w._execute_commands.assert_called_once_with(['echo other'])

    def test_typing_from_footer_returns_activation_to_filtered_result(self):
        menu = self._open_project_menu_with_keyboard()
        self._move_to_menu_point(menu, menu.actionGeometry(menu.footer_actions[1]).center())
        self.assertIs(menu.activeAction(), menu.footer_actions[1])
        QTest.keyClicks(self.app.focusWidget(), 'other')
        self.assertEqual(menu.search_box.text(), 'other')
        self.assertNotIn(menu.activeAction(), menu.footer_actions)
        self.assertEqual(menu.command_list.currentRow(), 0)
        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Return)
        self.w._execute_commands.assert_called_once_with(['echo other'])

    def test_up_from_first_footer_selects_last_command(self):
        menu = self._open_project_menu_with_keyboard()
        self._move_to_menu_point(menu, menu.actionGeometry(menu.footer_actions[0]).center())
        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Up)
        self.assertNotIn(menu.activeAction(), menu.footer_actions)
        self.assertEqual(menu.command_list.currentRow(), 1)
        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Return)
        self.w._execute_commands.assert_called_once_with(['echo selected'])

    def test_keyboard_activation_after_hiding_search(self):
        menu = self._open_project_menu_with_keyboard()
        point = menu.actionGeometry(menu.search_toggle).center()
        self._move_to_menu_point(menu, point)
        QTest.mouseClick(menu.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
        self.app.processEvents()
        self.assertFalse(menu.search_box.isVisible())
        self.assertEqual(menu.command_list.selectedItems(), [menu.command_list.item(0)])
        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Return)
        self.w._execute_commands.assert_called_once_with(['echo other'])

    def test_preedit_return_preserves_menu_until_committed_query_is_confirmed(self):
        menu = self._open_project_menu_with_keyboard()
        field = menu.search_box
        self.app.sendEvent(field, QInputMethodEvent('zhong', []))
        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Down)
        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Return)
        self.assertTrue(menu.isVisible())
        self.assertEqual(menu.command_list.currentRow(), 0)
        self.w._execute_commands.assert_not_called()
        commit = QInputMethodEvent()
        commit.setCommitString('中文')
        self.app.sendEvent(field, commit)
        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Backspace)
        self.assertEqual(field.text(), '中')
        self.assertEqual(menu.command_list.count(), 1)
        QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Return)
        self.w._execute_commands.assert_called_once_with(['echo selected'])

    def test_down_from_filtered_results_reaches_footer_in_one_press(self):
        managed = Mock()
        self.w.manage_local_presets_requested.connect(managed)
        for query in ('other', 'missing'):
            with self.subTest(query=query):
                menu = self._open_project_menu_with_keyboard()
                QTest.keyClicks(self.app.focusWidget(), query)
                QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Down)
                self.assertIs(menu.activeAction(), menu.actions()[-3])
                QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Down)
                self.assertIs(menu.activeAction(), menu.actions()[-2])
                QTest.keyClick(self.app.focusWidget(), Qt.Key.Key_Return)
                self.w._execute_commands.assert_not_called()
                self.menu.clear()
        self.assertEqual(managed.call_count, 2)

    def test_context_menu_defers_presets_and_releases_actions(self):
        source = Mock(return_value=[{'name': 'Local', 'commands': ['echo local']}])
        self.w.local_quick_commands_provider = source
        self.w.quick_commands_provider = lambda: [{'name': 'Global', 'commands': ['echo global']}]
        self.w.show()
        self.w.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.w))
        before = len(self.w.findChildren(QAction))
        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(10, 10))

        def exercise(menu, pos):
            menus = [a.menu() for a in menu.actions() if isinstance(a.menu(), _QuickCommandMenu)]
            global_menu, local_menu = menus
            self.assertIsNone(global_menu.command_list)
            self.assertIsNone(local_menu.command_list)
            menu.popup(pos)
            for _ in range(2):
                local_menu.popup(pos + QPoint(menu.width(), 0))
                self.app.processEvents()
                self.assertEqual(local_menu.command_list.count(), 1)
                self.assertEqual(local_menu.command_list.item(0).text(), 'Local')
                local_menu.hide()
            self.assertIsNone(global_menu.command_list)
            global_menu.popup(pos + QPoint(menu.width(), 0))
            self.app.processEvents()
            if not global_menu.search_toggle.isChecked():
                global_menu.search_toggle.trigger()
            QTest.keyClicks(global_menu.search_box, 'global')
            QTest.keyClick(global_menu.search_box, Qt.Key.Key_Return)
            self.w._execute_commands.assert_called_with(['echo global'])
            self.assertFalse(menu.isVisible())

        with patch.object(QMenu, 'exec', exercise):
            for _ in range(3):
                self.w.contextMenuEvent(event)
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.assertEqual(len(self.w.findChildren(QAction)), before)
        self.assertEqual(source.call_count, 3)
        self.assertEqual(self.w._execute_commands.call_count, 3)

    def test_add_command_receives_click_after_search_is_disabled(self):
        self.w.show()
        self.w.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.w))
        presets = [{'name': f'Command {i}', 'commands': ['echo ok']} for i in range(100)]
        self.w.local_quick_commands_provider = lambda: presets
        add = Mock()
        self.w.add_local_command_requested.connect(add)
        pos = self.app.primaryScreen().availableGeometry().bottomRight() - QPoint(400, 90)
        self.w._add_quick_command_menu(self.menu, pos, 'ctx.local_quick_commands',
                                       self.w._populate_local_commands_menu, self.w.add_local_command_requested,
                                       self.w.manage_local_presets_requested, 'ctx.manage_local_presets')
        menu = self.menu.actions()[0].menu()
        self.menu.popup(pos)
        self.menu.setActiveAction(menu.menuAction())
        QTest.keyClick(self.menu, Qt.Key.Key_Right)
        self.assertTrue(QTest.qWaitForWindowExposed(menu))
        for enabled in (True, False):
            point = menu.actionGeometry(menu.search_toggle).center()
            QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=point)
            self.app.processEvents()
            self.assertEqual(menu.search_box.isVisible(), enabled)
        point = menu.mapToGlobal(menu.actionGeometry(menu.footer_actions[0]).center())
        target = self.app.widgetAt(point)
        self.assertIs(target, menu)
        QTest.mouseClick(target, Qt.MouseButton.LeftButton, pos=target.mapFromGlobal(point))
        add.assert_called_once_with()
        self.w._execute_commands.assert_not_called()

    def test_short_commands_fill_popup_with_wide_footer(self):
        self.w.local_quick_commands_provider = lambda: [
            {'name': 'ssh 13', 'commands': ['ssh 13']} for _ in range(40)]
        submenu = _QuickCommandMenu('Local commands', self.menu)
        self.w._populate_local_commands_menu(submenu)
        footer = submenu.addAction('Show Frequently Used Local Commands')
        footer.setCheckable(True)
        self.w._fit_quick_command_menu(submenu, QPoint(30, 30))
        submenu.popup(QPoint(30, 30))
        self.assertTrue(QTest.qWaitForWindowExposed(submenu))
        listing = submenu.command_list
        self.assertEqual(listing.geometry(), submenu.actionGeometry(submenu.command_list_action))
        self.assertGreaterEqual(submenu.actionGeometry(footer).width(),
                                submenu.fontMetrics().horizontalAdvance(footer.text() + '✓') + 32)
        submenu.close()

    def test_small_window_keeps_search_and_footer_on_screen(self):
        self.w.resize(420, 100)
        self.w.show()
        self.assertTrue(QTest.qWaitForWindowExposed(self.w))
        self.w.local_quick_commands_provider = lambda: [
            {'name': str(i), 'commands': ['echo ok']} for i in range(100)]
        submenu = _QuickCommandMenu('Local commands', self.menu)
        self.w._populate_local_commands_menu(submenu)
        submenu.addAction('Add')
        submenu.addAction('Manage')
        bounds = self.w.windowHandle().screen().availableGeometry()
        pos = bounds.bottomRight() - QPoint(10, 10)
        self.w._fit_quick_command_menu(submenu, pos)
        submenu.popup(pos)
        self.assertTrue(QTest.qWaitForWindowExposed(submenu))
        for checked in (True, False):
            submenu.search_toggle.setChecked(checked)
            self.app.processEvents()
            self.assertGreater(submenu.command_list.height(), self.w.height())
            self.assertTrue(bounds.contains(submenu.geometry()), (bounds, submenu.geometry()))
            for action in submenu.footer_actions:
                self.assertTrue(submenu.rect().contains(submenu.actionGeometry(action)))
        submenu.close()

    def test_project_menu_fits_short_list_beyond_terminal_window(self):
        self.w.resize(420, 240)
        self.w.show()
        self.assertTrue(QTest.qWaitForWindowExposed(self.w))
        self.w.local_quick_commands_provider = lambda: [
            {'name': f'Command {i}', 'commands': [f'echo {i}']} for i in range(6)
        ] + [{'name': 'Collect notes', 'commands': ['echo notes'], 'category': 'Reports'}]
        submenu = _QuickCommandMenu('Local commands', self.menu)
        self.w._populate_local_commands_menu(submenu)
        submenu.addAction('Add')
        submenu.addAction('Manage')
        screen_bounds = self.w.windowHandle().screen().availableGeometry()
        pos = screen_bounds.bottomRight() - QPoint(10, 10)
        self.w._fit_quick_command_menu(submenu, pos, scope='local')
        submenu.popup(pos)
        try:
            self.assertTrue(QTest.qWaitForWindowExposed(submenu))
            listing = submenu.command_list
            for checked in (False, True, False):
                submenu.search_toggle.setChecked(checked)
                self.app.processEvents()
                self.assertEqual(listing.count(), 7)
                self.assertEqual(listing.verticalScrollBar().maximum(), 0)
                self.assertFalse(listing.verticalScrollBar().isVisible())
                self.assertTrue(listing.viewport().rect().contains(listing.visualItemRect(listing.item(6))))
                self.assertGreater(submenu.height(), self.w.height())
                self.assertTrue(screen_bounds.contains(submenu.geometry()))
        finally:
            submenu.close()

    def test_long_submenu_scrolls_inside_popup_and_runs_last_preset(self):
        self.w.show()
        self.w.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.w))
        self.w.resize(640, self.w.windowHandle().screen().availableGeometry().height() - 100)
        self.app.processEvents()
        long_name = 'Long command 中文 & ' * 20
        presets = [{'name': f'Command {i}', 'commands': [f'echo {i}']} for i in range(100)]
        presets[-1]['name'] = long_name.strip()
        presets[3]['pinned'] = True
        presets[9]['pinned'] = True
        self.w.local_quick_commands_provider = lambda: presets
        submenu = _QuickCommandMenu('Local commands', self.menu)
        self.menu.addMenu(submenu)
        self.w._populate_local_commands_menu(submenu)
        manage = Mock()
        add_action = submenu.addAction('Add')
        manage_action = submenu.addAction('Manage', manage)
        pos = QPoint(30, 30)
        self.w._fit_quick_command_menu(submenu, pos)

        self.menu.popup(pos)
        self.menu.setActiveAction(submenu.menuAction())
        QTest.keyClick(self.menu, Qt.Key.Key_Right)
        self.assertTrue(QTest.qWaitForWindowExposed(submenu))
        self.app.processEvents()
        try:
            listing = submenu.command_list
            screen = self.app.screenAt(pos) or self.w.window().screen()
            budget = screen.availableGeometry().height() - 16
            self.assertLessEqual(submenu.height(), budget + submenu.fontMetrics().height())
            self.assertGreaterEqual(submenu.height(), budget - submenu.fontMetrics().height())
            self.assertTrue(screen.availableGeometry().contains(submenu.geometry()))
            self.assertEqual([listing.item(i).text() for i in range(4)],
                             ['★  Command 3', '★  Command 9', 'Command 0', 'Command 1'])
            self.assertEqual(listing.count(), len(presets))
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.assertFalse(any(action.data() is not None for action in submenu.findChildren(QAction)))
            scrollbar = listing.verticalScrollBar()
            self.assertGreater(scrollbar.maximum(), 0)
            footer = [add_action, manage_action, submenu.search_toggle]
            for enabled in (True, False, True, False):
                toggle_rect = submenu.actionGeometry(submenu.search_toggle)
                QTest.mouseClick(submenu, Qt.MouseButton.LeftButton, pos=toggle_rect.center())
                self.app.processEvents()
                self.assertTrue(submenu.isVisible())
                self.assertEqual(submenu.search_box.isVisible(), enabled)
                for action in footer:
                    rect = submenu.actionGeometry(action)
                    self.assertFalse(rect.isEmpty())
                    self.assertTrue(submenu.rect().contains(rect), (action.text(), rect, submenu.rect()))
                    self.assertFalse(listing.geometry().intersects(rect))
                    self.assertIsNone(submenu.childAt(rect.center()))
                    self.assertIs(submenu.actionAt(rect.center()), action)
                    self.assertTrue(screen.availableGeometry().contains(submenu.mapToGlobal(rect.bottomRight())))
            geometry = submenu.geometry()
            controls = [submenu.actionGeometry(action) for action in (add_action, manage_action)]
            self.assertTrue(all(submenu.rect().contains(rect) for rect in controls))
            scrollbar.setValue(scrollbar.maximum())
            self.app.processEvents()
            self.assertTrue(submenu.isVisible())
            self.assertEqual(submenu.geometry(), geometry)
            self.assertEqual(controls, [submenu.actionGeometry(action)
                                        for action in (add_action, manage_action)])

            last_command = listing.item(len(presets) - 1)
            self.assertEqual(last_command.toolTip(), presets[-1]['name'])
            visible_row = listing.visualItemRect(last_command).intersected(listing.viewport().rect())
            self.assertFalse(visible_row.isEmpty())
            QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton, pos=visible_row.center())
            self.w._execute_commands.assert_called_once_with(['echo 99'])
            manage.assert_not_called()
            self.assertFalse(self.menu.isVisible())
            self.assertFalse(submenu.isVisible())
        finally:
            submenu.close()
            self.menu.close()
