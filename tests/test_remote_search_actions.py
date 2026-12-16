"""Search result file operations use the visible selection and real remote paths."""
from concurrent.futures import Future
from pathlib import Path
import tempfile
from unittest import mock

from PyQt6.QtCore import QPoint, Qt, QItemSelectionModel
from PyQt6.QtGui import QKeySequence
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMenu
from message_box import MessageBox as QMessageBox

import explorer_clipboard
from i18n import t
from ssh_session import RemoteEntry
from tests.test_remote_explorer_logic import _Base


class TestSearchActions(_Base):
    def setUp(self):
        super().setUp()
        explorer_clipboard.clear()
        self.app.clipboard().clear()
        self.addCleanup(explorer_clipboard.clear)
        self.addCleanup(self.app.clipboard().clear)
        self.panel = self._panel()
        self.addCleanup(self.panel.close)
        self.panel._session = mock.Mock()
        self.panel._session.host_config.alias = 'test-host'
        self.panel._current_path = '/work'
        self.panel._stack.setCurrentWidget(self.panel._tree_page)
        self.panel._search_edit.setText('match')
        self.panel._search_timer.stop()
        self.panel._tree.hide()
        self.panel._search_results.show()
        self.entries = [RemoteEntry('match.txt', '/work/nested/match.txt', False),
                        RemoteEntry('match2.txt', '/work/other/match2.txt', False)]
        self.panel._on_search_results(self.panel._search_gen, self.entries, False)
        # A stale selection in the hidden tree must never be copied/deleted/pasted to.
        stale = self.panel._make_item(RemoteEntry('old', '/wrong/old', True))
        self.panel._tree.addTopLevelItem(stale)
        stale.setSelected(True)

    def select(self, *rows):
        view = self.panel._search_results
        view.clearSelection()
        for row in rows:
            view.item(row).setSelected(True)
        if rows:
            view.setCurrentRow(rows[-1], QItemSelectionModel.SelectionFlag.NoUpdate)

    def menu_action(self, row, label):
        panel = self.panel
        item = panel._search_results.item(row) if row is not None else None
        def execute(menu, *_args):
            actions = [action for action in menu.actions() if action.text() == label]
            self.assertEqual(len(actions), 1, [a.text() for a in menu.actions()])
            actions[0].trigger()
        with mock.patch.object(panel._search_results, 'itemAt', return_value=item), \
                mock.patch.object(QMenu, 'exec', execute):
            panel._on_search_context_menu(QPoint())

    def test_context_menu_signal_is_connected_and_copy_uses_clicked_entry(self):
        panel = self.panel
        self.select(1)
        with mock.patch.object(panel, '_begin_clipboard_staging') as stage:
            self.menu_action(0, t('remote.copy'))
        self.assertEqual([item[2] for item in explorer_clipboard.effective_items()],
                         ['/work/nested/match.txt'])
        stage.assert_called_once()
        self.assertEqual(panel._search_results.contextMenuPolicy(),
                         Qt.ContextMenuPolicy.CustomContextMenu)
        with mock.patch.object(panel, '_show_file_context_menu') as show:
            panel._search_results.customContextMenuRequested.emit(QPoint())
        show.assert_called_once()

    def test_multiselect_copy_survives_streaming_update(self):
        panel = self.panel
        self.select(0, 1)
        extra = RemoteEntry('match3.txt', '/work/match3.txt', False)
        panel._on_search_results(panel._search_gen, self.entries + [extra], False, True)
        self.assertEqual({e.path for e, _ in panel._selected_file_entries()},
                         {e.path for e in self.entries})
        with mock.patch.object(panel, '_begin_clipboard_staging'):
            self.menu_action(1, t('remote.copy'))
        self.assertEqual({item[2] for item in explorer_clipboard.effective_items()},
                         {e.path for e in self.entries})

    def test_paste_shortcut_targets_file_parent_directory_or_search_root(self):
        panel = self.panel
        with mock.patch.object(panel, '_clipboard_paste_into') as paste:
            self.select(0)
            panel._paste_via_shortcut()
            paste.assert_called_with('/work/nested')
            folder = RemoteEntry('matchdir', '/work/deep/matchdir', True)
            panel._on_search_results(panel._search_gen, [folder], False)
            self.select(0)
            panel._paste_via_shortcut()
            paste.assert_called_with(folder.path)
            self.select()
            panel._paste_via_shortcut()
            paste.assert_called_with('/work')

    def test_context_paste_uses_nested_file_parent_and_blank_uses_root(self):
        panel = self.panel
        with mock.patch('explorer_clipboard.has_pastable', return_value=True), \
                mock.patch('explorer_clipboard.describe', return_value='files'), \
                mock.patch.object(panel, '_clipboard_paste_into') as paste:
            label = t('remote.paste_with_label', label='files')
            self.menu_action(0, label)
            paste.assert_called_with('/work/nested')
            self.menu_action(None, label)
            paste.assert_called_with('/work')

    def test_actual_copy_paste_keys_on_result_view_leave_search_input_text(self):
        panel = self.panel
        panel.show()
        panel.activateWindow()
        panel._search_results.setFocus()
        self.select(0)
        self.app.processEvents()
        with mock.patch.object(panel, '_begin_clipboard_staging'), \
                mock.patch.object(panel, '_clipboard_paste_into') as paste:
            QTest.keySequence(panel._search_results, QKeySequence(QKeySequence.StandardKey.Copy))
            self.app.processEvents()
            self.assertEqual([item[2] for item in explorer_clipboard.effective_items()],
                             ['/work/nested/match.txt'])
            QTest.keySequence(panel._search_results, QKeySequence(QKeySequence.StandardKey.Paste))
            self.app.processEvents()
            paste.assert_called_once_with('/work/nested')
        # Native text shortcuts in the input must not invoke file operations.
        panel._search_edit.setFocus()
        panel._search_edit.selectAll()
        with mock.patch.object(panel, '_clipboard_copy_selection') as copy:
            QTest.keySequence(panel._search_edit, QKeySequence(QKeySequence.StandardKey.Copy))
            self.app.processEvents()
            copy.assert_not_called()
        self.assertEqual(self.app.clipboard().text(), 'match')

    def test_rename_nested_result_preserves_query_and_refreshes_search(self):
        panel = self.panel
        future = Future()
        panel._session.submit.return_value = future
        with mock.patch('remote_explorer_widget.QInputDialog.getText',
                        return_value=('renamed.txt', True)):
            self.menu_action(0, t('remote.rename'))
        panel._session.submit.assert_called_once_with(
            panel._session.rename, '/work/nested/match.txt', '/work/nested/renamed.txt')
        with mock.patch.object(panel, '_populate_tree_root') as populate:
            future.set_result(None)
            self.app.processEvents()
            populate.assert_not_called()
        self.assertEqual(panel._search_edit.text(), 'match')
        self.assertTrue(panel._search_timer.isActive())

    def test_name_conflict_allows_another_name_for_same_search_result(self):
        panel = self.panel
        first, second = Future(), Future()
        panel._session.submit.side_effect = [first, second]
        with mock.patch('remote_explorer_widget.QInputDialog.getText',
                        side_effect=[('occupied', True), ('available', True)]), \
                mock.patch('remote_explorer_widget.QMessageBox.warning') as warning:
            self.menu_action(0, t('remote.rename'))
            first.set_exception(FileExistsError())
            warning.assert_called_once_with(panel, t('remote.rename'),
                                            t('remote.rename_exists', name='occupied'))
            self.assertEqual(panel._session.submit.call_args.args,
                             (panel._session.rename, '/work/nested/match.txt', '/work/nested/available'))
            second.set_result(None)
            self.assertEqual(panel._search_edit.text(), 'match')

    def test_changed_query_does_not_reopen_old_rename_prompt(self):
        panel = self.panel
        future = Future()
        panel._session.submit.return_value = future
        with mock.patch('remote_explorer_widget.QInputDialog.getText',
                        side_effect=[('occupied', True), ('', False)]) as prompt, \
                mock.patch('remote_explorer_widget.QMessageBox.warning') as warning:
            messages = []
            panel.error_occurred.connect(messages.append)
            self.menu_action(0, t('remote.rename'))
            panel._search_edit.setText('another search')
            future.set_exception(FileExistsError())
            warning.assert_not_called()
            self.assertEqual(messages, [t('remote.rename_exists', name='occupied')])
            self.assertEqual(prompt.call_count, 1)
            self.assertEqual(panel._session.submit.call_count, 1)

    def test_delete_multiselection_and_download_action_pass_real_targets(self):
        panel = self.panel
        self.select(0, 1)
        with mock.patch.object(panel, '_download_entries_to_local') as download:
            self.menu_action(0, t('remote.download'))
        self.assertEqual([e.path for e, _ in download.call_args.args[0]],
                         [e.path for e in self.entries])
        pending = [Future(), Future()]
        panel._session.submit.side_effect = pending
        with mock.patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes) as prompt:
            self.menu_action(0, t('remote.delete'))
        self.assertIn('test-host', prompt.call_args.args[2])
        self.assertEqual(prompt.call_args.kwargs['details'].splitlines(), [e.path for e in self.entries])
        self.assertEqual([call.args[1] for call in panel._session.submit.call_args_list],
                         [e.path for e in self.entries])
        for future in pending:
            future.set_result(None)
        self.assertEqual(panel._search_edit.text(), 'match')
        self.assertTrue(panel._search_timer.isActive())

    def test_refresh_upload_and_copy_path_keep_search_context(self):
        panel = self.panel
        self.menu_action(0, t('remote.copy_path'))
        self.assertEqual(self.app.clipboard().text(), '/work/nested/match.txt')
        panel._on_refresh()
        panel._session.invalidate_cache.assert_called_once_with(None)
        self.assertEqual(panel._search_edit.text(), 'match')
        with mock.patch.object(panel, '_populate_tree_root') as populate:
            panel._refresh_upload_target(None, '/work/deep')
        populate.assert_not_called()
        self.assertTrue(panel._search_timer.isActive())

    def test_copy_then_paste_same_folder_uses_duplicate_name_and_keeps_search(self):
        panel = self.panel
        self.select(0)
        with mock.patch.object(panel, '_begin_clipboard_staging'):
            panel._clipboard_copy_selection()
        with mock.patch.object(panel, '_begin_transfer_job', return_value=None), \
                mock.patch.object(panel, '_remote_listing_entries',
                                  return_value={'match.txt': self.entries[0]}), \
                mock.patch.object(panel, '_remote_to_remote') as transfer, \
                mock.patch.object(panel, '_populate_tree_root') as populate:
            panel._clipboard_paste_into('/work/nested')
        transfer.assert_called_once_with(
            panel._session, panel._session,
            '/work/nested/match.txt', '/work/nested/match (1).txt')
        populate.assert_not_called()
        self.assertEqual(panel._search_edit.text(), 'match')
        self.assertTrue(panel._search_timer.isActive())

    def test_batch_download_preserves_files_appearing_after_submit(self):
        from PyQt6.QtWidgets import QFileDialog

        entries = [(RemoteEntry('notes.txt', f'/{folder}/notes.txt', False), None)
                   for folder in ('spring', 'summer')]
        session = self.panel._session
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
                QFileDialog, 'getExistingDirectory', return_value=folder):
            jobs = [Future(), Future()]
            session.submit.side_effect = jobs
            session.download_with_progress.side_effect = lambda path, dest, cb: Path(dest).write_text(path)
            self.panel._download_entries_to_local(entries)
            target = Path(folder, 'notes.txt')
            target.write_text('existing')
            for call, job in zip(session.submit.call_args_list, jobs):
                fn, *args = call.args
                job.set_result(fn(*args))
            self.app.processEvents()
            status = self.panel._download_status
            self.assertEqual(status.label.text(), t("remote.download_saved_count", count=2))
            self.assertIn(str(Path(folder, "notes (2).txt")), status.label.toolTip())
            self.assertFalse(status.folder.isHidden())
            self.assertEqual(target.read_text(), 'existing')
            self.assertEqual(Path(folder, 'notes (1).txt').read_text(), '/spring/notes.txt')
            self.assertEqual(Path(folder, 'notes (2).txt').read_text(), '/summer/notes.txt')

    def test_download_status_retranslates_without_restarting_transfer(self):
        from i18n import get_language, set_language
        self.addCleanup(set_language, get_language())
        status = self.panel._download_status
        entry = self.entries[0]
        group = status.enqueue(self.panel._session, [entry])
        for language in ('ar', 'ko'):
            set_language(language)
            status.apply_language()
            self.assertEqual(status.label.text(), t('remote.download_waiting', name=entry.name))
        status._progress(group, entry.path, 2, 10)
        set_language('ar')
        status.apply_language()
        self.assertIn(t('remote.downloading', name=entry.name, done=self.panel._fmt_size(2),
                        total=self.panel._fmt_size(10)), status.label.text())
        self.assertEqual(status.bar.value(), 200)
        status._completed(group, entry.name, '')
        set_language('ko')
        status.apply_language()
        self.assertEqual(status.label.text(), t('remote.download_saved', name=entry.name))
        self.assertEqual(status.pending, 0)
        self.assertEqual(status.saved, [entry.name])

    def test_queued_download_cancel_and_retry_preserve_the_original_requests(self):
        panel = self.panel
        session = panel._session
        failed, skipped, retried = Future(), Future(), Future()
        session.submit.side_effect = [failed, skipped, retried]
        status = panel._download_status
        with tempfile.TemporaryDirectory() as folder:
            panel._save_remote_entries(session, self.entries[:2], folder=folder)
            _, cancel_request = list(status.tasks)
            status._cancel_task(cancel_request)
            self.assertTrue(skipped.cancelled())
            failed.set_exception(EOFError())
            with mock.patch.object(panel, '_toast_error'):
                self.app.processEvents()
            self.assertEqual(status.cancelled, 1)
            self.assertFalse(status.retry.isHidden())
            status.retry.click()
            args = session.submit.call_args.args
            self.assertEqual(args[1], self.entries[0])
            self.assertEqual(args[2], folder)
            self.assertEqual(session.submit.call_count, 3)
            retried.set_result(str(Path(folder, self.entries[0].name)))
            self.app.processEvents()
            self.assertFalse(status.folder.isHidden())

    def test_download_retry_returns_only_when_the_original_host_reconnects(self):
        from ssh_session import HostConfig

        panel = self.panel
        original = panel._session
        original.host_config = HostConfig('original', 'files.example.test')
        failure = Future()
        original.submit.return_value = failure
        status = panel._download_status
        with tempfile.TemporaryDirectory() as folder:
            panel._save_remote_entries(original, self.entries[:1], folder=folder)
            failure.set_exception(EOFError('connection lost'))
            with mock.patch.object(panel, '_toast_error'):
                self.app.processEvents()
            panel._disconnect()

            other = mock.Mock()
            other.host_config = HostConfig('other', 'other.example.test')
            panel._session = other
            status.restore_failures(other)
            self.assertTrue(status.isHidden())
            other.submit.assert_not_called()

            reconnected = mock.Mock()
            reconnected.host_config = original.host_config
            reconnected.submit.return_value = Future()
            panel._session = reconnected
            status.restore_failures(reconnected)
            self.assertFalse(status.retry.isHidden())
            status.retry.click()
            self.assertEqual(reconnected.submit.call_args.args[1:3], (self.entries[0], folder))

    def test_disconnect_retries_queued_and_known_failures_without_replaying_a_saved_file(self):
        from ssh_session import HostConfig

        panel = self.panel
        original = panel._session
        original.host_config = HostConfig('original', 'files.example.test')
        done, running, queued, failed, cancelled = [Future() for _ in range(5)]
        original.submit.side_effect = [done, running, queued, failed, cancelled]
        entries = [RemoteEntry(f'file-{index}.txt', f'/work/file-{index}.txt', False)
                   for index in range(5)]
        status = panel._download_status
        with tempfile.TemporaryDirectory() as folder:
            panel._save_remote_entries(original, entries, folder=folder)
            self.assertTrue(running.set_running_or_notify_cancel())
            done.set_result(str(Path(folder, entries[0].name)))
            failed.set_exception(EOFError('connection lost'))
            status._cancel_task(list(status.tasks)[4])
            panel._disconnect()  # Completion signals are still queued.
            self.assertTrue(queued.cancelled())

            reconnected = mock.Mock()
            reconnected.host_config = original.host_config
            reconnected.submit.side_effect = [Future(), Future()]
            panel._session = reconnected
            status.restore_failures(reconnected)
            status.retry.click()
            self.assertEqual([call.args[1] for call in reconnected.submit.call_args_list], entries[2:4])
            self.app.processEvents()

    def test_overlapping_saves_show_queue_and_ignore_previous_session(self):
        from PyQt6.QtWidgets import QFileDialog

        panel = self.panel
        status = panel._download_status
        first, second, other_host = Future(), Future(), Future()
        panel._session.submit.side_effect = [first, second]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
                QFileDialog, 'getSaveFileName', side_effect=[
                    (str(Path(folder, entry.name)), '') for entry in self.entries
                ]) as chooser:
            for entry in self.entries:
                panel._download_to_local(entry)
            self.assertEqual(chooser.call_args.args[2], str(Path(folder, self.entries[1].name)))
            self.assertIn('1/2', status.label.text())
            old_group = status.group
            first.set_result(str(Path(folder, self.entries[0].name)))
            self.app.processEvents()
            self.assertIn('2/2', status.label.text())
            panel._disconnect()
            self.assertTrue(status.isHidden())
            panel._session = mock.Mock()
            panel._session.submit.return_value = other_host
            panel._save_remote_entries(panel._session, [self.entries[0]], folder=folder)
            new_text = status.label.text()
            status.progress.emit(old_group, self.entries[1].path, 42, 100)
            second.set_exception(EOFError())
            with mock.patch.object(panel, '_toast_error') as error:
                self.app.processEvents()
                error.assert_not_called()
            self.assertEqual(status.label.text(), new_text)
            self.assertEqual(status.pending, 1)

    def test_idle_timeout_waits_for_download_and_restarts_after_completion(self):
        panel = self.panel
        session = panel._session
        future = Future()
        session.submit.return_value = future
        panel._mfa_keep_secs = 60
        with tempfile.TemporaryDirectory() as folder:
            panel._save_remote_entries(session, [self.entries[0]], folder=folder)
            panel._last_activity = -10_000
            panel._check_idle_timeout()
            self.assertIs(panel._session, session)
            future.set_result(str(Path(folder, 'match.txt')))
            self.app.processEvents()
            panel._check_idle_timeout()
            self.assertIs(panel._session, session)
            panel._last_activity = -10_000
            panel._check_idle_timeout()
            session.disconnect.assert_called_once()

    def test_download_selection_cancel_and_partial_failure(self):
        from PyQt6.QtWidgets import QFileDialog

        self.select(0, 1)
        panel = self.panel
        status = panel._download_status
        with mock.patch.object(QFileDialog, 'getExistingDirectory', return_value=''):
            self.menu_action(0, t('remote.download'))
        panel._session.submit.assert_not_called()
        self.assertTrue(status.isHidden())

        jobs = [Future(), Future()]
        panel._session.submit.side_effect = jobs
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
                QFileDialog, 'getExistingDirectory', return_value=folder), mock.patch.object(
                panel, '_toast_error') as error:
            self.menu_action(0, t('remote.download'))
            self.assertIn('1/2', status.label.text())
            self.assertFalse(status.bar.isHidden())
            self.assertTrue(status.folder.isHidden())
            jobs[0].set_exception(EOFError())
            self.app.processEvents()
            error.assert_not_called()
            self.assertIn('2/2', status.label.text())
            saved = str(Path(folder, 'match2.txt'))
            jobs[1].set_result(saved)
            self.app.processEvents()
            self.assertEqual(status.label.text(), t('remote.download_result', saved=1, failed=1))
            self.assertTrue(status.bar.isHidden())
            error.assert_called_once_with('/work/nested/match.txt: EOFError')
            with mock.patch('remote_explorer_widget.QDesktopServices.openUrl', return_value=True) as opened:
                status.folder.click()
            self.assertEqual(Path(opened.call_args.args[0].toLocalFile()), Path(folder))
            status.dismiss.click()
            self.assertTrue(status.isHidden())

    def test_remote_clipboard_snapshots_do_not_reuse_editor_or_previous_copy(self):
        self.select(0)
        panel = self.panel
        entry = self.entries[0]
        entry.size = 4
        clipboard = self.app.clipboard()
        with tempfile.TemporaryDirectory() as folder, mock.patch(
                'remote_explorer_widget._remote_cache_root', return_value=folder):
            from remote_explorer_widget import _editor_cache_path
            editor = Path(_editor_cache_path('test-host', entry.path, entry.name))
            editor.write_bytes(b'edit')
            copies = []
            for data in (b'aaaa', b'bbbb'):
                future = Future()
                panel._session.submit.return_value = future
                panel._session.download.side_effect = lambda path, dst: Path(dst).write_bytes(data)
                panel._clipboard_copy_selection()
                self.assertFalse(clipboard.mimeData().hasUrls())
                prepare, = panel._session.submit.call_args.args
                future.set_result(prepare())
                copies.append(Path(clipboard.mimeData().urls()[0].toLocalFile()))
                self.assertEqual(explorer_clipboard.effective_items()[0][:3],
                                 ('remote', 'test-host', entry.path))
            self.assertEqual([path.read_bytes() for path in copies], [b'aaaa', b'bbbb'])
            self.assertEqual(editor.read_bytes(), b'edit')

    def test_late_clipboard_completion_does_not_replace_newer_copy_of_same_text(self):
        self.select(0)
        panel = self.panel
        first, second = Future(), Future()
        panel._session.submit.side_effect = [first, second]
        panel._clipboard_copy_selection()
        panel._clipboard_copy_selection()
        from PyQt6.QtCore import QThreadPool
        with tempfile.TemporaryDirectory() as folder:
            older, newer = Path(folder, 'older'), Path(folder, 'newer')
            older.mkdir()
            newer.mkdir()
            first.set_result((str(older), []))
            clipboard = self.app.clipboard()
            self.assertFalse(clipboard.mimeData().hasUrls())
            clipboard.setText(self.entries[0].path)
            second.set_result((str(newer), []))
            self.assertFalse(clipboard.mimeData().hasUrls())
            self.assertTrue(QThreadPool.globalInstance().waitForDone(3000))
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_destroyed_panel_reclaims_a_queued_clipboard_result(self):
        from concurrent.futures import ThreadPoolExecutor
        from PyQt6 import sip
        from PyQt6.QtCore import QThreadPool
        from remote_explorer_widget import RemoteExplorerPanel

        with tempfile.TemporaryDirectory() as folder, mock.patch(
                'remote_explorer_widget._remote_cache_root', return_value=folder), ThreadPoolExecutor(1) as worker:
            panel = RemoteExplorerPanel()
            job = Future()
            panel._session = session = mock.Mock()
            session.host_config.alias = 'test-host'
            session.submit.return_value = job
            session.download.side_effect = lambda path, dst: Path(dst).write_text(path)
            try:
                panel._clipboard_copy_selection(self.entries[0])
                prepare, = session.submit.call_args.args

                def finish():
                    job.set_result(prepare())

                worker.submit(finish).result(timeout=3)
                self.assertTrue(list(Path(folder).glob('copy-*')))
            finally:
                sip.delete(panel)  # completion is queued, but the receiver no longer exists
            self.app.processEvents()
            self.assertTrue(QThreadPool.globalInstance().waitForDone(3000))
            self.assertFalse(list(Path(folder).glob('copy-*')))
            self.assertFalse(self.app.clipboard().mimeData().hasUrls())

    def test_disconnected_panel_ignores_late_clipboard_and_batch_errors(self):
        from PyQt6.QtWidgets import QFileDialog
        self.select(0)
        panel = self.panel
        copy_job, batch_job = Future(), Future()
        panel._session.submit.side_effect = [copy_job, batch_job]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
                QFileDialog, 'getExistingDirectory', return_value=folder), mock.patch.object(
                QMessageBox, 'warning') as warning:
            panel._clipboard_copy_selection()
            panel._download_entries_to_local([(self.entries[0], None)])
            panel.close()
            copy_job.set_exception(EOFError())
            batch_job.set_exception(EOFError())
            self.assertFalse(self.app.clipboard().mimeData().hasUrls())
            warning.assert_not_called()

    def test_multiselect_clipboard_failure_cleans_up_and_retry_publishes_all(self):
        self.select(0, 1)
        panel = self.panel
        clipboard = self.app.clipboard()
        def download(path, dst):
            if path == self.entries[1].path:
                raise EOFError()
            Path(dst).write_bytes(b'first')
        with tempfile.TemporaryDirectory() as folder, mock.patch(
                'remote_explorer_widget._remote_cache_root', return_value=folder), \
                mock.patch.object(QMessageBox, 'warning') as warning:
            panel._session.download.side_effect = download
            for retry in (False, True):
                if retry:
                    panel._session.download.side_effect = lambda path, dst: Path(dst).write_text(path)
                future = Future()
                panel._session.submit.return_value = future
                panel._clipboard_copy_selection()
                prepare, = panel._session.submit.call_args.args
                try:
                    future.set_result(prepare())
                except Exception as exc:
                    future.set_exception(exc)
                if retry:
                    paths = [Path(url.toLocalFile()) for url in clipboard.mimeData().urls()]
                    self.assertEqual({p.read_text() for p in paths}, {e.path for e in self.entries})
                else:
                    self.assertFalse(clipboard.mimeData().hasUrls())
                    self.assertEqual(list(Path(folder).iterdir()), [])
                    self.assertIn('EOFError', warning.call_args.args[-1])

    def test_folder_download_and_open_containing_folder(self):
        panel = self.panel
        with mock.patch.object(panel, '_navigate_to_path') as navigate:
            self.menu_action(0, t('remote.open_containing_folder'))
        navigate.assert_called_once_with('/work/nested')
        folder = RemoteEntry('matchdir', '/work/deep/matchdir', True)
        panel._on_search_results(panel._search_gen, [folder], False)
        with mock.patch.object(panel, '_download_entries_to_local') as download:
            self.menu_action(0, t('remote.download'))
        download.assert_called_once_with([(folder, None)])

    def test_search_status_rows_do_not_copy_hidden_tree_selection(self):
        panel = self.panel
        panel._on_search_results(panel._search_gen, [], False, True)
        self.select(0)
        with mock.patch.object(panel, '_begin_clipboard_staging') as stage:
            panel._clipboard_copy_selection()
        stage.assert_not_called()
        self.assertEqual(panel._selected_file_entries(), [])
