"""git 面板 commit / checkout 异步化测试

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_git_async_ops.py -v

commit 与 checkout 原来在 GUI 线程同步执行（_run_git 超时上限 30s，
pre-commit hook / 大仓库下会冻结整个窗口），现改为在后台线程
执行。这里用真实临时仓库端到端验证异步路径的行为与结果。
"""
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _git(repo, *args):
    return subprocess.run(
        ['git', '-C', repo, *args],
        capture_output=True, text=True, check=True,
        env={**os.environ,
             'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
             'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'},
    ).stdout.strip()


class TestGitAsyncOps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix='git_async_test_')
        self.repo = self._tmp.name
        _git(self.repo, 'init', '-b', 'main')
        with open(os.path.join(self.repo, 'a.txt'), 'w') as f:
            f.write('hello\n')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-m', 'init')
        # 面板的 commit 走 GitManager 自己 spawn 的 git，不带 _git() 那套身份
        # 环境变量。CI runner（Linux/Windows）没有全局 git 身份、gecos 又是
        # 空的，git 自动探测邮箱失败会以 "Author identity unknown" 拒绝提交
        # （macOS runner 因 gecos 有全名而侥幸通过）→ 仓库级配置身份自洽
        _git(self.repo, 'config', 'user.name', 't')
        _git(self.repo, 'config', 'user.email', 't@t')

        from git_widget import GitPanel
        self.panel = GitPanel()
        # 失败路径会经 error_occurred 弹模态 QMessageBox，offscreen 下会永久阻塞；
        # 换成记到列表——断言失败时能看到底层 git 报错，而不是只有结果不符
        try:
            self.panel._git_manager.error_occurred.disconnect()
        except TypeError:
            pass
        self.git_errors = []
        self.panel._git_manager.error_occurred.connect(self.git_errors.append)
        self.panel.set_repository(self.repo)
        self._wait_workers()  # set_repository 触发的初始刷新先跑完

    def tearDown(self):
        from PyQt6.QtCore import QEvent
        self.panel.shutdown()
        # 先把 GitManager 的文件监视器和 5s 轮询停掉，再删仓库目录。否则
        # 旧面板还盯着一个正在消失的 .git（kqueue 事件 + 又起 git 子进程），
        # 而 processEvents() 并不处理 deleteLater —— 上一个用例的面板会一直
        # 活到模块结束，几个用例叠起来就是 macOS runner 上那个随机段错误。
        try:
            self.panel._git_manager._stop_watching()
        except Exception:
            pass  # 已经停过或对象已销毁
        self.panel.deleteLater()
        self.app.processEvents()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)   # 真删掉
        self.app.processEvents()
        self._tmp.cleanup()

    def _wait_workers(self, timeout=10.0):
        """跑事件循环直到所有后台 worker 完成（含 done 信号派发）"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            busy = (self.panel._index_operation_running or self.panel._commit_running
                    or self.panel._checkout_running or self.panel._refresh_running
                    or self.panel._status_refresh_running
                    or self.panel._message_generation is not None
                    or self.panel._show_status_timer.isActive() or self.panel._active_workers)
            if not busy:
                return
            time.sleep(0.01)
        raise TimeoutError("git workers did not finish")

    def test_fetch_refreshes_once_after_success_or_partial_failure(self):
        with patch.object(self.panel, '_refresh_all_async') as refresh:
            for result in (True, False):
                refresh.reset_mock()
                with patch.object(self.panel.git_manager, 'fetch', return_value=result) as fetch:
                    self.panel._fetch_async(force=True)
                    self.panel._fetch_async(force=True)
                    self._wait_workers()
                    fetch.assert_called_once_with()
                self.assertFalse(self.panel._fetch_running)
                refresh.assert_called_once_with()

    def test_commit_runs_in_background_and_succeeds(self):
        with open(os.path.join(self.repo, 'b.txt'), 'w') as f:
            f.write('new\n')
        _git(self.repo, 'add', 'b.txt')
        self.panel.commit_widget.message_input.setPlainText('feat: async commit')

        self.panel._on_commit('feat: async commit')
        # 调用立即返回且处于忙碌态（工作在后台线程）
        self.assertTrue(self.panel._commit_running)
        self.assertFalse(self.panel.commit_widget.commit_btn.isEnabled())

        self._wait_workers()
        self.assertEqual(_git(self.repo, 'log', '-1', '--format=%s'),
                         'feat: async commit',
                         msg=f"git errors: {self.git_errors}")
        # 成功后：清空输入框、按钮恢复
        self.assertEqual(self.panel.commit_widget.message_input.toPlainText(), '')
        self.assertTrue(self.panel.commit_widget.commit_btn.isEnabled())
        from i18n import t
        self.assertEqual(self.panel.commit_widget.commit_btn.text(), t("git.commit_action"))

    def test_commit_preserves_draft_typed_while_worker_runs(self):
        Path(self.repo, "draft.txt").write_text("example", encoding="utf-8")
        _git(self.repo, "add", "draft.txt")
        editor = self.panel.commit_widget.message_input
        editor.setPlainText("First change")
        self.panel.commit_widget._on_commit()
        editor.setPlainText("Next change")
        self._wait_workers()
        self.assertEqual(_git(self.repo, "log", "-1", "--format=%s"), "First change")
        self.assertEqual(editor.toPlainText(), "Next change")

    def test_commit_waits_for_the_preceding_stage_all(self):
        manager = self.panel.git_manager
        real_stage_all = manager.stage_all
        entered, release, committed = Event(), Event(), Event()
        real_commit = manager.commit

        def stage_all():
            entered.set()
            if not release.wait(5):
                return False
            return real_stage_all()

        def commit(message):
            committed.set()
            return real_commit(message)

        Path(self.repo, 'catalog.txt').write_text('Example entry\n', encoding='utf-8')
        self.panel.commit_widget.message_input.setPlainText('Add example catalog')
        with patch.object(manager, 'stage_all', stage_all), patch.object(manager, 'commit', commit):
            self.panel.changes_widget.stage_all_btn.click()
            try:
                self.assertTrue(entered.wait(5))
                self.panel.commit_widget.commit_btn.click()
                self.assertTrue(self.panel._commit_running)
                self.assertFalse(committed.wait(0.2))
            finally:
                release.set()
            self._wait_workers()
        self.assertEqual(_git(self.repo, 'log', '-1', '--format=%s'), 'Add example catalog')
        self.assertEqual(_git(self.repo, 'show', 'HEAD:catalog.txt'), 'Example entry')

    def test_generate_waits_for_all_pending_stages_and_stops_on_failure(self):
        panel = self.panel
        widget = panel.commit_widget
        manager = panel.git_manager
        original = manager.stage_file
        host = SimpleNamespace(get_git_llm_config=lambda: {'cli': 'codex'})
        for outcome in ('failure', 'edited', 'cancel', 'success'):
            with self.subTest(outcome=outcome):
                entered, release = Event(), Event()
                widget.message_input.setPlainText('draft')
                for name in ('apples.txt', 'pears.txt'):
                    Path(self.repo, name).write_text(outcome + ' ' + name, encoding='utf-8')

                def slow_stage(path):
                    entered.set()
                    return release.wait(5) and outcome != 'failure' and original(path)

                with (patch.object(manager, 'stage_file', slow_stage),
                      patch.object(panel, '_find_main_window', return_value=host),
                      patch('local_ai_cli.executable', return_value='codex'),
                      patch('local_ai_cli.generate', return_value='docs: list fruits') as ai,
                      patch.object(panel, '_collect_diff_for_message', wraps=panel._collect_diff_for_message) as read):
                    panel._on_stage_file('apples.txt')
                    try:
                        self.assertTrue(entered.wait(4))
                        panel._on_stage_file('pears.txt')
                        widget.generate_btn.click()
                        self.assertIsNotNone(panel._waiting_generation)
                        if outcome == 'cancel':
                            widget.generate_btn.click()
                        if outcome == 'edited':
                            widget.message_input.setPlainText('keep this')
                        read.assert_not_called()
                    finally:
                        release.set()
                    self._wait_workers()
                    if outcome == 'success':
                        ai.assert_called_once()
                        for name in ('apples.txt', 'pears.txt'):
                            self.assertIn('+success ' + name, ai.call_args.args[1])
                        self.assertEqual(widget.message_input.toPlainText(), 'docs: list fruits')
                    else:
                        ai.assert_not_called()
                        read.assert_not_called()
                        self.assertEqual(widget.message_input.toPlainText(),
                                         'keep this' if outcome == 'edited' else 'draft')

    def test_failed_staging_leaves_queued_commit_draft_and_index_intact(self):
        entered, release = Event(), Event()

        def fail_stage_all():
            entered.set()
            release.wait(5)
            return False

        Path(self.repo, 'catalog.txt').write_text('Existing staged entry\n', encoding='utf-8')
        _git(self.repo, 'add', 'catalog.txt')
        head = _git(self.repo, 'rev-parse', 'HEAD')
        editor = self.panel.commit_widget.message_input
        editor.setPlainText('Update example catalog')
        with patch.object(self.panel.git_manager, 'stage_all', fail_stage_all):
            self.panel.changes_widget.stage_all_btn.click()
            try:
                self.assertTrue(entered.wait(5))
                self.panel.commit_widget.commit_btn.click()
            finally:
                release.set()
            self._wait_workers()
        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(_git(self.repo, 'diff', '--cached', '--name-only'), 'catalog.txt')
        self.assertEqual(editor.toPlainText(), 'Update example catalog')

    def test_generate_rejects_reasoning_only_then_fills_commit_message(self):
        Path(self.repo, 'a.txt').write_text('ready\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        config = {'api_base': 'https://api.minimax.io/v1/chat/completions',
                  'model': 'MiniMax-M3', 'max_tokens': 4096}
        responses = []
        for content, finish_reason in (
            ('<think>unfinished reasoning', 'length'),
            (None, 'stop'),
            ('<think>analysis</think>\n\x60\x60\x60\nfix: update readiness\n\x60\x60\x60', 'stop'),
        ):
            response = Mock(status_code=200)
            response.json.return_value = {'choices': [{
                'message': {'content': content}, 'finish_reason': finish_reason,
            }]}
            responses.append(response)
        widget = self.panel.commit_widget
        widget.message_input.setPlainText('keep the draft')
        with (patch.object(self.panel, '_find_main_window',
                           return_value=SimpleNamespace(get_git_llm_config=lambda: config)),
              patch('git_widget.QMessageBox.warning') as warning,
              patch('requests.post', side_effect=responses) as post):
            for count in (1, 2):
                widget.generate_btn.click()
                self._wait_workers()
                self.assertEqual(warning.call_count, count)
                self.assertEqual(widget.message_input.toPlainText(), 'keep the draft')
                self.assertTrue(widget.generate_btn.isEnabled())
            widget.generate_btn.click()
            self._wait_workers()
            self.assertEqual(warning.call_count, 2)
            self.assertEqual(widget.message_input.toPlainText(), 'fix: update readiness')
            self.assertTrue(widget.generate_btn.isEnabled())
            self.assertEqual(post.call_args.args[0], config['api_base'])
            payload = post.call_args.kwargs['json']
            self.assertEqual(payload['thinking'], {'type': 'disabled'})
            self.assertTrue(payload['reasoning_split'])
            self.assertEqual(payload['max_completion_tokens'], 1024)
            self.assertNotIn('max_tokens', payload)
            self.assertIn('+ready', payload['messages'][1]['content'])

    def test_generate_preserves_literal_thinking_tags_in_commit_messages(self):
        from git_widget import _CommitMessageWorker

        subject = 'fix(parser): preserve <think> and </think> literals'
        body = 'docs: show the reasoning tags\n\nThe literal <thinking> markup stays in the output.'
        examples = (
            (subject, subject),
            ('  <THINK>private analysis</THINK>\n<thinking>more</thinking>\n' + subject, subject),
            ('analysis without opening marker\n</think>\n' + subject, subject),
            (body, body),
            ('<thinking>only partial reasoning', ''),
            ('<think>only reasoning</think>', ''),
            ('analysis without answer\n</think>', ''),
        )
        for raw, expected in examples:
            with self.subTest(raw=raw):
                self.assertEqual(_CommitMessageWorker._clean(raw), expected)

    def test_generated_draft_warns_on_index_content_changes_without_blocking_commit(self):
        from i18n import t

        path = Path(self.repo, 'a.txt')
        panel = self.panel
        widget = panel.commit_widget
        host = SimpleNamespace(get_git_llm_config=lambda: {'cli': 'codex'}, statusbar=Mock())

        def refresh():
            panel._refresh_all_async()
            self._wait_workers()

        def stage(text):
            path.write_text(text, encoding='utf-8')
            _git(self.repo, 'add', 'a.txt')
            refresh()

        with (patch.object(panel, '_find_main_window', return_value=host),
              patch('local_ai_cli.executable', return_value='codex'),
              patch('local_ai_cli.generate', return_value='docs: add chapter')):
            stage('chapter A')
            widget.generate_btn.click()
            self._wait_workers()
            state = panel.draft_state()
            self.assertIsNotNone(state[1])
            path.write_text('chapter B', encoding='utf-8')
            refresh()
            self.assertFalse(widget.staged_changed)
            stage('chapter B')
            self.assertTrue(widget.staged_changed)
            self.assertIn(t('git.staged_updated'), panel._generation_tooltip())
            host.statusbar.showMessage.assert_called_once()
            self.assertEqual(widget.message_input.toPlainText(), state[0])
            widget.message_input.insertPlainText(' manually edited')
            self.assertTrue(widget.staged_changed)
            widget.message_input.undo()
            self.assertTrue(widget.staged_changed)
            stage('chapter A')
            self.assertFalse(widget.staged_changed)
            panel._on_unstage_all()
            self._wait_workers()
            refresh()
            self.assertTrue(widget.staged_changed)
            widget.generate_btn.click()
            self._wait_workers()
            self.assertFalse(widget.staged_changed)
            stage('chapter C')
            self.assertTrue(widget.staged_changed)
            widget.commit_btn.click()
            self._wait_workers()
            self.assertFalse(widget.staged_changed)
            self.assertEqual(_git(self.repo, 'log', '-1', '--format=%s'), state[0])

    def test_worktree_draft_matches_full_stage_but_not_partial_or_unseen_content(self):
        repo = Path(self.repo)
        first, second = repo / 'a.txt', repo / 'pear #2.txt'
        second.write_text('pear', encoding='utf-8')
        _git(self.repo, 'add', second.name)
        _git(self.repo, 'commit', '-m', 'add pear')
        first.write_text('apple', encoding='utf-8')
        second.write_text('ripe pear', encoding='utf-8')
        panel = self.panel
        widget = panel.commit_widget
        host = SimpleNamespace(get_git_llm_config=lambda: {'cli': 'codex'}, statusbar=Mock())

        def refresh():
            panel._refresh_all_async()
            self._wait_workers()

        with (patch.object(panel, '_find_main_window', return_value=host),
              patch('local_ai_cli.executable', return_value='codex'),
              patch('local_ai_cli.generate', return_value='docs: describe fruit')):
            widget.generate_btn.click()
            self._wait_workers()
            widget.message_input.insertPlainText('.')
            _git(self.repo, 'add', '-A')
            refresh()
            self.assertFalse(widget.staged_changed)
            host.statusbar.showMessage.assert_not_called()
            with patch.object(panel, '_check_staged_patch') as compare:
                refresh()
                compare.assert_not_called()
            _git(self.repo, 'restore', '--staged', second.name)
            refresh()
            self.assertTrue(widget.staged_changed)
            _git(self.repo, 'add', second.name)
            refresh()
            self.assertFalse(widget.staged_changed)
            first.write_text('different apple', encoding='utf-8')
            _git(self.repo, 'add', first.name)
            refresh()
            self.assertTrue(widget.staged_changed)
            widget.generate_btn.click()
            self._wait_workers()
            self.assertFalse(widget.staged_changed)
            widget.message_input.undo()
            self.assertTrue(widget.staged_changed)
            widget.message_input.redo()
            self.assertFalse(widget.staged_changed)

    def test_edited_draft_tracks_new_files_until_cleared(self):
        repo = Path(self.repo)
        (repo / 'a.txt').write_text('guide', encoding='utf-8')
        (repo / 'appendix.txt').write_text('unseen contents', encoding='utf-8')
        panel = self.panel
        widget = panel.commit_widget
        editor = widget.message_input
        host = SimpleNamespace(get_git_llm_config=lambda: {'cli': 'codex'})
        with (patch.object(panel, '_find_main_window', return_value=host),
              patch('local_ai_cli.executable', return_value='codex'),
              patch('local_ai_cli.generate', return_value='docs: edit guide')):
            widget.generate_btn.click()
            self._wait_workers()
            editor.insertPlainText('.')
            panel._on_stage_all()
            self._wait_workers()
            panel._refresh_all_async()
            self._wait_workers()
            self.assertTrue(widget.staged_changed)
            editor.undo()
            self.assertTrue(widget.staged_changed)
            editor.undo()
            self.assertFalse(widget.staged_changed)
            editor.redo()
            self.assertTrue(widget.staged_changed)
            editor.selectAll()
            editor.insertPlainText('')
            self.assertFalse(widget.staged_changed)
            editor.insertPlainText('docs: edit guide')
            self.assertFalse(widget.staged_changed)
            editor.undo()
            editor.undo()
            self.assertTrue(widget.staged_changed)
            editor.clear()
            editor.insertPlainText('new manual message')
            self.assertIsNone(panel.draft_state()[1])
            self.assertFalse(widget.staged_changed)

    def test_generate_tooltip_tracks_displayed_scope_and_model(self):
        from PyQt6.QtCore import QEvent, QPoint
        from PyQt6.QtGui import QHelpEvent
        from git_manager import GitFile, FileStatus
        from i18n import t

        cfg = {'cli': 'codex', 'cli_options': {'codex': {'model': 'sample-model'}}}
        host = SimpleNamespace(get_git_llm_config=lambda: cfg)
        changes = self.panel.changes_widget
        btn = self.panel.commit_widget.generate_btn
        new = GitFile('notes.txt', FileStatus.UNTRACKED)
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch.object(self.panel, '_commit_language', return_value='en')):
            changes.update_files([], [new])
            self.app.sendEvent(btn, QHelpEvent(QEvent.Type.ToolTip, QPoint(), QPoint()))
            self.assertIn('English', btn.toolTip())
            self.assertIn('codex · sample-model', btn.toolTip())
            self.assertIn(t('git.untracked_paths_only'), btn.toolTip())
            cfg.clear()
            cfg.update(model='example-model')
            changes.update_files([GitFile('guide.txt', FileStatus.MODIFIED)], [new])
            tip = self.panel._generation_tooltip()
            self.assertIn(t('git.staged_changes', n=1), tip)
            self.assertNotIn(t('git.untracked_paths_only'), tip)
            self.assertIn('example-model', tip)
            new.is_conflict = True
            changes.update_files([], [new])
            self.assertIn(t('git.generate_unresolved_conflicts', n=1), self.panel._generation_tooltip())

    def test_generate_bounds_large_diff_and_detects_change_beyond_prompt(self):
        path = Path(self.repo, 'a.txt')
        prefix = ''.join(f'第 {i:04d} 行文本\n' for i in range(2300))
        path.write_text(prefix + 'original tail\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://example.test/v1', 'model': 'test'})
        widget = self.panel.commit_widget
        widget.message_input.setPlainText('keep existing draft')
        response = Mock(status_code=200)
        response.json.return_value = {'choices': [{'message': {'content': 'fix: old result'}}]}

        def respond(*_args, **_kwargs):
            path.write_text(prefix + 'updated tail\n', encoding='utf-8')
            _git(self.repo, 'add', 'a.txt')
            return response

        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('git_widget.QMessageBox.information') as info,
              patch('requests.post', side_effect=respond) as post):
            widget.generate_btn.click()
            self._wait_workers()
            text = post.call_args.kwargs['json']['messages'][1]['content'].split('\n\n', 1)[1]
            trimmed, marker = text.rsplit('\n', 1)
            self.assertEqual(len(trimmed), 16000)
            self.assertEqual(marker, '...[truncated]...')
            self.assertNotIn('original tail', trimmed)
            info.assert_called_once()
            self.assertEqual(widget.message_input.toPlainText(), 'keep existing draft')

        host.statusbar = Mock()
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('requests.post', return_value=response)):
            widget.generate_btn.click()
            self._wait_workers()
        from i18n import t
        host.statusbar.showMessage.assert_called_once_with(t('git.diff_truncated', n=16000), 8000)
        widget.message_input.undo()
        self.assertEqual(widget.message_input.toPlainText(), 'keep existing draft')

    def test_generate_shows_provider_errors_returned_with_http_200(self):
        Path(self.repo, 'a.txt').write_text('ready\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://api.minimax.io/v1', 'model': 'MiniMax-M3'})
        widget = self.panel.commit_widget
        widget.message_input.setPlainText('existing draft')
        response = Mock(status_code=200)
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('git_widget.QMessageBox.warning') as warning,
              patch('requests.post', return_value=response)):
            for body, code in (
                ({'base_resp': {'status_code': 1002, 'status_msg': 'rate limit'}}, '1002'),
                ({'error': {'code': 'insufficient_quota', 'message': 'quota exhausted'}},
                 'insufficient_quota'),
            ):
                response.json.return_value = body
                widget.generate_btn.click()
                self._wait_workers()
                self.assertIn(code, warning.call_args.args[2])
                self.assertEqual(widget.message_input.toPlainText(), 'existing draft')
                self.assertTrue(widget.generate_btn.isEnabled())
            self.assertEqual(warning.call_count, 2)

    def test_generate_keeps_gateway_query_parameters_on_chat_endpoint(self):
        from git_widget import _CommitMessageWorker

        response = Mock(status_code=200)
        response.json.return_value = {'choices': [{'message': {'content': 'fix: sample'}}]}
        expected = 'https://example.test/gateway/v1/chat/completions?api-version=1&tenant=a%2Fb'
        with patch('requests.post', return_value=response) as request:
            for url in (
                ' https://example.test/gateway/v1/?api-version=1&tenant=a%2Fb ',
                expected,
            ):
                worker = _CommitMessageWorker({'api_base': url, 'model': ' chat-model '}, 'diff', 'en')
                completed = Mock()
                worker.succeeded.connect(completed)
                worker.run()
                self.assertEqual(request.call_args.args[0], expected)
                self.assertEqual(request.call_args.kwargs['json']['model'], 'chat-model')
                completed.assert_called_once_with('fix: sample')

    def test_generated_messages_undo_to_manual_draft_one_by_one(self):
        widget = self.panel.commit_widget
        edit = widget.message_input
        edit.insertPlainText('draft')
        versions = ['draft', 'docs: add guide\n\n- Add glossary', 'docs: update glossary']
        for text in versions[1:]:
            widget.replace_with_generated_message(text)
        widget.replace_with_generated_message(versions[-1])
        for expected in reversed(versions[:-1]):
            edit.undo()
            self.assertEqual(edit.toPlainText(), expected)
        for expected in versions[1:]:
            edit.redo()
            self.assertEqual(edit.toPlainText(), expected)
        widget.set_message('another repository')
        self.assertFalse(edit.document().isUndoAvailable())

    def test_commit_language_upgrade_and_restart(self):
        import json

        directory = Path(self.repo, '.git', 'preferences')
        directory.mkdir()
        path = directory / '.smart_terminal_config.json'
        env = dict(os.environ, STELLAR_DATA_DIR=str(directory))
        script = """
import sys
from PyQt6.QtWidgets import QApplication
from git_widget import GitPanel
from i18n import set_language
app = QApplication([])
set_language('tr')
panel = GitPanel()
assert panel._generation_language() == sys.argv[1]
if len(sys.argv) > 2:
    panel._set_commit_language(sys.argv[2])
panel.shutdown()
"""

        def run(*args):
            subprocess.run([sys.executable, '-c', script, *args], check=True,
                           cwd=Path(__file__).resolve().parents[1], env=env, timeout=20)

        run('tr')
        old = {'language': 'tr', 'editor_word_wrap': False}
        path.write_text(json.dumps(old), encoding='utf-8')
        run('tr', 'en')
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual({k: saved[k] for k in old}, old)
        self.assertEqual(saved['git_commit_language'], 'en')
        run('en', 'auto')
        run('tr')

    def test_commit_language_shared_menu_persistence_and_generation(self):
        from PyQt6.QtWidgets import QMenu
        from git_widget import GitPanel
        from i18n import SUPPORTED_LANGUAGES, get_language, set_language, t

        self.addCleanup(set_language, get_language())
        set_language('tr')
        path = Path(self.repo, '.git', 'preferences.json')
        config_path = patch('app_config.get_config_path', return_value=path)
        config_path.start()
        self.addCleanup(config_path.stop)
        other = GitPanel()
        self.addCleanup(other.deleteLater)
        self.addCleanup(other.shutdown)

        def choose(panel, expected, choice=None):
            def inspect(menu, pos):
                language_menu = next(a.menu() for a in menu.actions()
                                     if a.text().startswith(t('git.commit_language')))
                actions = {a.data(): a for a in language_menu.actions() if a.isCheckable()}
                self.assertEqual(set(actions), {'auto', *SUPPORTED_LANGUAGES})
                self.assertEqual([k for k, a in actions.items() if a.isChecked()], [expected])
                if choice:
                    actions[choice].trigger()
            with patch.object(QMenu, 'exec', inspect):
                panel.header.settings_btn.click()

        widget = self.panel.commit_widget
        widget.message_input.setPlainText('draft')
        choose(other, 'auto', 'en')
        choose(self.panel, 'en')
        self.assertEqual(widget.message_input.toPlainText(), 'draft')
        self.assertEqual(get_language(), 'tr')
        with patch('app_config.update_config', return_value=False), patch('git_widget.QMessageBox.warning') as warn:
            choose(other, 'en', 'de')
            warn.assert_called_once()
        choose(self.panel, 'en')
        widget.message_input.clear()
        Path(self.repo, 'guide.txt').write_text('New chapter', encoding='utf-8')
        _git(self.repo, 'add', 'guide.txt')
        config = {'api_base': 'https://example.test/v1', 'model': 'test'}
        host = SimpleNamespace(get_git_llm_config=lambda: config)
        response = Mock(status_code=200)
        response.json.return_value = {'choices': [{'message': {'content': 'docs: add chapter'}}]}
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('requests.post', return_value=response) as post,
              patch('local_ai_cli.executable', return_value='/example/bin/agy'),
              patch('local_ai_cli.generate', return_value='docs: add chapter') as generate):
            widget.generate_btn.click()
            self._wait_workers()
            self.assertIn('in English', post.call_args.kwargs['json']['messages'][0]['content'])
            set_language('fr')
            config.clear()
            config.update(cli='agy', name='Catalog')
            widget.generate_btn.click()
            self._wait_workers()
            self.assertIn('in English', generate.call_args.args[1])
            choose(other, 'en', 'auto')
            choose(self.panel, 'auto')
            widget.generate_btn.click()
            self._wait_workers()
            self.assertEqual(generate.call_count, 2)
            self.assertIn('en français', generate.call_args.args[1])

    def test_generate_requests_commit_in_selected_language(self):
        from i18n import get_language, set_language

        self.addCleanup(set_language, get_language())
        Path(self.repo, 'a.txt').write_text('ready\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        config = {'api_base': 'https://example.test/v1', 'model': 'test'}
        host = SimpleNamespace(get_git_llm_config=lambda: config)
        response = Mock(status_code=200)
        response.json.return_value = {'choices': [{'message': {'content': 'fix: sample'}}]}
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('requests.post', return_value=response) as post):
            for code, expected in [('ja', '日本語'), ('es', 'español'), ('ko', '한국어'), ('ar', 'العربية'),
                                   ('de', 'Deutsch'), ('it', 'italiano'), ('pt', 'português'),
                                   ('zh-TW', '繁體中文'), ('ru', 'русском'), ('tr', 'Türkçe')]:
                with self.subTest(language=code):
                    set_language(code)
                    self.panel.commit_widget.generate_btn.click()
                    self._wait_workers()
                    prompt = post.call_args.kwargs['json']['messages'][0]['content']
                    self.assertIn(expected, prompt)

    def test_cancel_during_initial_and_final_git_reads(self):
        Path(self.repo, 'a.txt').write_text('revised note', encoding='utf-8')
        panel = self.panel
        widget = panel.commit_widget
        host = SimpleNamespace(get_git_llm_config=lambda: {'cli': 'codex'})
        original = panel._collect_diff_for_message
        for stop_at in (1, 2):
            entered, release = Event(), Event()
            widget.message_input.setPlainText('manual draft')
            calls = []

            def read(path):
                calls.append(path)
                if len(calls) == stop_at:
                    entered.set()
                    release.wait(5)
                return original(path)

            with (patch.object(panel, '_find_main_window', return_value=host),
                  patch.object(panel, '_collect_diff_for_message', side_effect=read),
                  patch('local_ai_cli.executable', return_value='codex'),
                  patch('local_ai_cli.generate', return_value='docs: old reply') as ai):
                try:
                    widget.generate_btn.click()
                    self._wait_for_generation_event(entered.is_set)
                    widget.generate_btn.click()
                    self.assertIsNone(panel._message_generation)
                finally:
                    release.set()
                self._wait_workers()
                self.assertEqual(ai.call_count, stop_at - 1)
                self.assertEqual(widget.message_input.toPlainText(), 'manual draft')

    def test_cancel_generation_ignores_late_api_and_allows_immediate_retry(self):
        import requests
        from i18n import t

        Path(self.repo, 'a.txt').write_text('revised chapter', encoding='utf-8')
        widget = self.panel.commit_widget
        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://example.test/v1', 'model': 'test'})
        for result in ('success', 'error'):
            entered, release = Event(), Event()
            widget.message_input.setPlainText('draft')

            def respond(*args, **kwargs):
                late = not entered.is_set()
                if late:
                    entered.set()
                    release.wait(6)
                    if result == 'error':
                        raise requests.Timeout()
                reply = Mock(status_code=200)
                reply.json.return_value = {'choices': [{'message': {
                    'content': 'docs: old' if late else 'docs: current'}}]}
                return reply

            with (patch.object(self.panel, '_find_main_window', return_value=host),
                  patch('requests.post', side_effect=respond),
                  patch('git_widget.QMessageBox.warning') as warning):
                try:
                    widget.generate_btn.click()
                    self._wait_for_generation_event(entered.is_set)
                    self.assertIn(t('git.cancel_generation'), widget.generate_btn.text())
                    widget.generate_btn.click()
                    self.assertEqual(widget.message_input.toPlainText(), 'draft')
                    self.assertEqual(widget.generate_btn.text(), t('git.generate_msg'))
                    widget.generate_btn.click()
                    self._wait_for_generation_event(lambda: widget.message_input.toPlainText() == 'docs: current')
                finally:
                    release.set()
                self._wait_workers()
                self.assertEqual(widget.message_input.toPlainText(), 'docs: current')
                warning.assert_not_called()

    def _wait_for_generation_event(self, ready):
        deadline = time.monotonic() + 4
        while not ready() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(ready())

    def test_cancel_generation_interrupts_cli_and_preserves_manual_edits(self):
        Path(self.repo, 'a.txt').write_text('new entry', encoding='utf-8')
        widget = self.panel.commit_widget
        host = SimpleNamespace(get_git_llm_config=lambda: {'cli': 'codex'})
        entered, stopped = Event(), Event()

        def slow_cli(provider, prompt, cancelled, **kwargs):
            entered.set()
            deadline = time.monotonic() + 5
            while not cancelled() and time.monotonic() < deadline:
                time.sleep(.01)
            if cancelled():
                stopped.set()
            return ''

        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('local_ai_cli.executable', return_value='codex'),
              patch('local_ai_cli.generate', side_effect=slow_cli),
              patch('git_widget.QMessageBox.warning') as warning):
            widget.generate_btn.click()
            self._wait_for_generation_event(entered.is_set)
            widget.message_input.setPlainText('typed while waiting')
            widget.generate_btn.click()
            self._wait_workers()
            self.assertTrue(stopped.is_set())
            self.assertEqual(widget.message_input.toPlainText(), 'typed while waiting')
            warning.assert_not_called()

    def test_cancel_icon_only_appears_during_generation(self):
        from PyQt6.QtCore import QCoreApplication, QEvent, QPointF
        from PyQt6.QtGui import QEnterEvent

        widget = self.panel.commit_widget
        button = widget.generate_btn

        def icon_color():
            image = button.icon().pixmap(button.iconSize()).toImage()
            return image.pixelColor(image.rect().center()).name()

        self.assertTrue(button.icon().isNull())
        widget.set_generating(True)
        QCoreApplication.sendEvent(button, QEvent(QEvent.Type.Leave))
        self.assertEqual(icon_color(), '#ffd166')
        QCoreApplication.sendEvent(button, QEnterEvent(QPointF(), QPointF(), QPointF()))
        self.assertEqual(icon_color(), '#ffe29a')
        QCoreApplication.sendEvent(button, QEvent(QEvent.Type.Leave))
        self.assertEqual(icon_color(), '#ffd166')
        widget.set_generating(False)
        self.assertTrue(button.icon().isNull())

    def test_language_refresh_keeps_generate_button_busy(self):
        from i18n import get_language, set_language, t

        self.addCleanup(set_language, get_language())
        widget = self.panel.commit_widget
        widget.set_generating(True)
        set_language('fr')
        self.panel.apply_language()
        self.assertTrue(widget.generate_btn.isEnabled())
        self.assertIn(t('git.cancel_generation'), widget.generate_btn.text())
        widget.set_generating(False)
        self.assertEqual(widget.generate_btn.text(), t('git.generate_msg'))

    def test_generate_prompts_before_reading_diff_when_openai_key_is_missing(self):
        from message_box import MessageBox as QMessageBox
        from i18n import t

        profile = {'api_base': 'https://api.openai.com/v1', 'model': 'test', 'api_key': ' '}
        host = SimpleNamespace(get_git_llm_config=lambda: profile, _show_llm_config=Mock())
        widget = self.panel.commit_widget
        widget.message_input.setPlainText('draft')
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch.object(self.panel, '_run_git_async') as collect,
              patch('git_widget.QMessageBox.warning') as warning,
              patch('requests.post') as post):
            warning.return_value = QMessageBox.StandardButton.Cancel
            widget.generate_btn.click()
            self.assertEqual(warning.call_args.args[2], t('git.generate_missing_openai_key'))
            host._show_llm_config.assert_not_called()
            warning.return_value = QMessageBox.StandardButton.Open
            widget.generate_btn.click()
            host._show_llm_config.assert_called_once_with(selected_config=profile)
            collect.assert_not_called()
            post.assert_not_called()
            self.assertEqual(widget.message_input.toPlainText(), 'draft')
            self.assertTrue(widget.generate_btn.isEnabled())

    def test_git_role_uses_cli_without_api_fields(self):
        Path(self.repo, 'guide.txt').write_text('Sample chapter', encoding='utf-8')
        _git(self.repo, 'add', 'guide.txt')
        host = SimpleNamespace(get_git_llm_config=lambda: {'cli': 'agy', 'name': 'Catalog'})
        widget = self.panel.commit_widget
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('local_ai_cli.executable', return_value='/example/bin/agy'),
              patch('local_ai_cli.generate', return_value='docs: add a chapter') as generate,
              patch('requests.post') as post):
            widget.generate_btn.click()
            self._wait_workers()
            self.assertIn('Sample chapter', generate.call_args.args[1])
            self.assertEqual(widget.message_input.toPlainText(), 'docs: add a chapter')
            post.assert_not_called()

        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('local_ai_cli.executable', return_value=None),
              patch('git_widget.QMessageBox.warning') as warning,
              patch.object(self.panel, '_run_git_async') as collect):
            widget.generate_btn.click()
            self.assertIn('agy', warning.call_args.args[2])
            collect.assert_not_called()

    def test_generate_reports_invalid_gateway_settings_without_request(self):
        from i18n import t

        Path(self.repo, 'a.txt').write_text('ready\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        profile = {'api_base': '   ', 'model': 'test'}
        host = SimpleNamespace(get_git_llm_config=lambda: profile.copy())
        widget = self.panel.commit_widget
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('git_widget.QMessageBox.warning') as warning,
              patch('requests.post') as post):
            widget.generate_btn.click()
            self.assertEqual(warning.call_args.args[1], t('git.generate_no_config_title'))
            profile['api_base'] = True
            widget.generate_btn.click()
            self.assertEqual(warning.call_args.args[1], t('git.generate_no_config_title'))
            for invalid in ('example.test/v1', 'https://[bad', 'https://example.test:abc'):
                profile['api_base'] = invalid
                with patch.object(self.panel, '_run_git_async') as collect:
                    widget.generate_btn.click()
                    collect.assert_not_called()
            self.assertIn(t('git.generate_invalid_url'), warning.call_args.args[2])
            self.assertEqual(warning.call_count, 5)
            post.assert_not_called()
            self.assertTrue(widget.generate_btn.isEnabled())

    def test_generation_diagnostics_distinguish_billing_quota_and_truncation(self):
        from git_widget import _CommitMessageWorker, logger
        from i18n import t

        cases = [
            ('api.minimax.io', 200, {'base_resp': {'status_code': 2062}}, 'inactive_plan', '2062'),
            ('api.minimaxi.com', 402, {'error': {'code': 1008}}, 'balance', '1008'),
            ('api.deepseek.com', 402, {}, 'balance', '-'),
            ('gateway.test', 402, {'error': {'code': 2062}}, 'billing', '2062'),
            ('gateway.test', 429, {'error': {'type': 'insufficient_quota'}}, 'quota', 'insufficient_quota'),
            ('gateway.test', 429, {}, 'rate_limit', '-'),
            ('gateway.test', 403, {'error': 'no active token plan subscription'}, 'inactive_plan', '-'),
            ('api.minimax.io', 200, {'choices': [{'finish_reason': 'length',
                                                  'message': {'content': 'partial'}}]}, 'output_limit', '-'),
        ]
        for host, status, body, category, code in cases:
            with self.subTest(host=host, category=category):
                config = {'api_base': f'https://{host}/v1', 'model': 'garden-v2'}
                worker = _CommitMessageWorker(config, 'private patch', 'en')
                errors = []
                worker.failed.connect(errors.append)
                response = Mock(status_code=status)
                response.json.return_value = body
                with patch('requests.post', return_value=response) as post, self.assertLogs(logger) as logs:
                    worker.run()
                post.assert_called_once()
                self.assertEqual(len(errors), 1)
                self.assertIn(t('git.generate_' + category), errors[0])
                self.assertIn('garden-v2', errors[0])
                self.assertIn(f'model=garden-v2 http={status} api_code={code}', logs.output[0])
                if host.startswith('api.minimax'):
                    self.assertIn('provider=MiniMax', logs.output[0])
                self.assertNotIn('private patch', logs.output[0])
                self.assertNotIn('partial', logs.output[0])

    def test_generation_never_logs_raw_errors_or_credentials(self):
        from git_widget import _CommitMessageWorker, logger

        config = {'api_base': 'https://gateway.test/v1?token=hidden-token',
                  'api_key': 'sample-secret', 'model': 'garden\ninjected'}
        worker = _CommitMessageWorker(config, 'private-patch', 'en')
        response = Mock(status_code=500)
        with patch('requests.post', return_value=response), self.assertLogs(logger) as logs:
            for code in ('sample-secret', 'hidden-token', 'bad\ninjected', 'private-patch'):
                response.json.return_value = {'error': {'code': code, 'message': 'private-patch'}}
                worker.run()
        for value in ('sample-secret', 'hidden-token', 'injected', 'private-patch', 'gateway.test'):
            self.assertNotIn(value, str(logs.output))

    def test_generate_masks_credentials_in_http_and_connection_errors(self):
        import requests
        from git_widget import _CommitMessageWorker
        from i18n import t

        config = {
            'api_base': 'https://gateway.test/v1?token=example-query%2Fsecret',
            'api_key': 'example-private-api-key',
            'model': 'test',
            'proxy': 'http://user:example-proxy-secret@proxy.test:8080',
            'timeout': 7,
        }
        response = Mock(status_code=429)
        response.json.return_value = {'error': {'code': 'rate_limit',
            'message': 'Rejected example-private-api-key and example-query/secret '
                       'via http://user:example-proxy-secret@proxy.test:8080'}}
        raw = Mock(status_code=401, text='x' * 290 + 'example-private-api-key')
        raw.json.side_effect = ValueError
        received = Mock()
        worker = _CommitMessageWorker(config, 'diff', 'en')
        worker.failed.connect(received)
        with patch('requests.post', side_effect=(
            response,
            requests.exceptions.ProxyError('proxy rejected ' + config['api_base']),
            requests.exceptions.ReadTimeout('timed out ' + config['api_base']),
            raw,
        )):
            for _ in range(4):
                worker.run()
        errors = [call.args[0] for call in received.call_args_list]
        self.assertIn('HTTP 429: rate_limit', errors[0])
        self.assertIn('ProxyError', errors[1])
        self.assertIn(t('git.generate_timeout', seconds=7), errors[2])
        self.assertIn('HTTP 401: ', errors[3])
        self.assertIn('[redacted]', errors[3])
        for secret in ('example-private', 'example-proxy-secret',
                       'example-query/secret', 'example-query%2Fsecret'):
            self.assertNotIn(secret, "\n".join(errors))

    def test_generate_discards_network_error_after_panel_shutdown(self):
        import requests
        from git_widget import _CommitMessageWorker

        Path(self.repo, 'a.txt').write_text('ready\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://example.test/v1', 'model': 'test'})
        widget = self.panel.commit_widget
        widget.message_input.setPlainText('keep this draft')
        started = Event()
        release = Event()

        def post(*_args, **_kwargs):
            started.set()
            release.wait(5)
            raise requests.exceptions.ConnectionError('connection lost after shutdown')

        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch.object(self.panel, '_SHUTDOWN_WAIT_MS', 20),
              patch('git_widget.QMessageBox.warning') as warning,
              patch('requests.post', side_effect=post)):
            widget.generate_btn.click()
            try:
                deadline = time.monotonic() + 4
                while not started.is_set() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(.01)
                self.assertTrue(started.is_set())
                worker = next(w for w in self.panel._active_workers
                              if isinstance(w, _CommitMessageWorker))
                self.panel.shutdown()
                self.assertIsNone(worker.parent())
            finally:
                release.set()
            self.assertTrue(worker.wait(5000))
            self.app.processEvents()
            warning.assert_not_called()
            self.assertEqual(widget.message_input.toPlainText(), 'keep this draft')

    def test_generate_rejects_filtered_and_nonfinal_model_responses(self):
        Path(self.repo, 'a.txt').write_text('ready\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://example.test/v1', 'model': 'test'})
        widget = self.panel.commit_widget
        response = Mock(status_code=200)
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('git_widget.QMessageBox.warning') as warning,
              patch('requests.post', return_value=response)):
            for count, (reason, fields) in enumerate((
                ('content_filter', {}),
                ('stop', {'refusal': 'I cannot provide the rest'}),
                ('tool_calls', {}),
                ('function_call', {}),
            ), 1):
                widget.message_input.setPlainText('keep the draft')
                response.json.return_value = {'choices': [{
                    'finish_reason': reason,
                    'message': {'content': 'fix: partial text', **fields},
                }]}
                widget.generate_btn.click()
                self._wait_workers()
                self.assertEqual(warning.call_count, count)
                self.assertEqual(widget.message_input.toPlainText(), 'keep the draft')
                self.assertTrue(widget.generate_btn.isEnabled())

    def test_generate_waits_for_merge_conflicts_to_be_resolved(self):
        from i18n import t

        path = Path(self.repo, 'a.txt')
        _git(self.repo, 'checkout', '-b', 'other')
        path.write_text('other branch\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        _git(self.repo, 'commit', '-m', 'other branch')
        _git(self.repo, 'checkout', 'main')
        path.write_text('main branch\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        _git(self.repo, 'commit', '-m', 'main branch')
        with self.assertRaises(subprocess.CalledProcessError):
            _git(self.repo, '-c', 'rerere.enabled=false', 'merge', '--no-edit', 'other')
        self.assertEqual(_git(self.repo, 'diff', '--name-only', '--diff-filter=U'), 'a.txt')

        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://example.test/v1', 'model': 'test'})
        widget = self.panel.commit_widget
        widget.message_input.setPlainText('keep the merge draft')
        response = Mock(status_code=200)
        response.json.return_value = {'choices': [{'message': {'content': 'fix: resolve conflict'}}]}
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('git_widget.QMessageBox.warning') as warning,
              patch('requests.post', return_value=response) as post):
            widget.generate_btn.click()
            self._wait_workers()
            post.assert_not_called()
            self.assertIn(t('git.generate_unresolved_conflicts', n=1), warning.call_args.args[2])
            self.assertEqual(widget.message_input.toPlainText(), 'keep the merge draft')
            path.write_text('resolved change\n', encoding='utf-8')
            _git(self.repo, 'add', 'a.txt')
            widget.generate_btn.click()
            self._wait_workers()
            post.assert_called_once()
            self.assertIn('+resolved change', post.call_args.kwargs['json']['messages'][1]['content'])
            self.assertEqual(widget.message_input.toPlainText(), 'fix: resolve conflict')

    def test_generate_handles_empty_repo_and_first_staged_commit(self):
        fresh = Path(self.repo, 'fresh')
        fresh.mkdir()
        _git(str(fresh), 'init', '-b', 'main')
        self.assertEqual(self.panel._collect_diff_for_message(str(fresh)), ('', ''))
        (fresh / 'first.txt').write_text('first commit\n', encoding='utf-8')
        _git(str(fresh), 'add', 'first.txt')
        diff, error = self.panel._collect_diff_for_message(str(fresh))
        self.assertEqual(error, '')
        self.assertIn('+first commit', diff)

    def test_generate_checks_staged_content_again_before_filling(self):
        from i18n import t

        path = Path(self.repo, 'a.txt')
        path.write_text('first index version\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://example.test/v1', 'model': 'test'})
        widget = self.panel.commit_widget
        widget.message_input.setPlainText('existing draft')

        def post(*args, **kwargs):
            prompt = kwargs['json']['messages'][1]['content']
            if 'first index version' in prompt:
                path.write_text('new index version\n', encoding='utf-8')
                _git(self.repo, 'add', 'a.txt')
                message = 'fix: old result'
            else:
                path.write_text('working tree only\n', encoding='utf-8')
                message = 'fix: current index'
            response = Mock(status_code=200)
            response.json.return_value = {'choices': [{'message': {'content': message}}]}
            return response

        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('git_widget.QMessageBox.information') as info,
              patch('requests.post', side_effect=post) as request):
            widget.generate_btn.click()
            self._wait_workers()
            self.assertEqual(info.call_args.args[1], t('git.generate_changes_updated_title'))
            self.assertEqual(widget.message_input.toPlainText(), 'existing draft')
            self.assertTrue(widget.generate_btn.isEnabled())
            widget.generate_btn.click()
            self._wait_workers()
            self.assertIn('new index version', request.call_args.kwargs['json']['messages'][1]['content'])
            self.assertEqual(info.call_count, 1)
            self.assertEqual(widget.message_input.toPlainText(), 'fix: current index')

    def test_generate_reads_only_staged_changes_and_uses_worktree_if_empty(self):
        root = Path(self.repo)
        (root / 'a.txt').write_text('staged edit\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        (root / 'a.txt').write_text('worktree edit\n', encoding='utf-8')
        (root / 'untracked-note.txt').write_text('untracked text\n', encoding='utf-8')
        diff, error = self.panel._collect_diff_for_message(self.repo)
        self.assertEqual(error, '')
        self.assertIn('staged edit', diff)
        self.assertNotIn('worktree edit', diff)
        self.assertNotIn('untracked-note.txt', diff)

        _git(self.repo, 'reset', 'HEAD', '--', 'a.txt')
        diff, error = self.panel._collect_diff_for_message(self.repo)
        self.assertEqual(error, '')
        self.assertIn('worktree edit', diff)
        self.assertIn('untracked-note.txt', diff)

    def test_generate_distinguishes_git_read_error_from_no_changes(self):
        from i18n import t

        missing = str(Path(self.repo, 'missing'))
        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://example.test/v1', 'model': 'test'})
        collect = self.panel._collect_diff_for_message
        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch.object(self.panel, '_collect_diff_for_message',
                           side_effect=lambda _: collect(missing)),
              patch('git_widget.QMessageBox.warning') as warning,
              patch('git_widget.QMessageBox.information') as info,
              patch('requests.post') as post):
            self.panel.commit_widget.generate_btn.click()
            self._wait_workers()
            warning.assert_called_once()
            self.assertIn(t('git_mgr.repo_path_missing', path=missing), warning.call_args.args[2])
            info.assert_not_called()
            post.assert_not_called()
            self.assertTrue(self.panel.commit_widget.generate_btn.isEnabled())

    def test_generate_preserves_draft_edited_while_request_is_running(self):
        Path(self.repo, 'a.txt').write_text('staged edit\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://example.test/v1', 'model': 'test'})
        widget = self.panel.commit_widget
        started = Event()
        release = Event()
        response = Mock(status_code=200)
        response.json.return_value = {
            'choices': [{'message': {'content': 'fix: generated'}}]}

        def post(*args, **kwargs):
            started.set()
            release.wait(5)
            return response

        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('requests.post', side_effect=post)):
            widget.generate_btn.click()
            deadline = time.monotonic() + 4
            try:
                while not started.is_set() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(.01)
                self.assertTrue(started.is_set())
                widget.message_input.setPlainText('my edited draft')
            finally:
                release.set()
            self._wait_workers()
        self.assertTrue(widget.generate_btn.isEnabled())
        self.assertEqual(widget.message_input.toPlainText(), 'my edited draft')

    def test_generate_discards_result_after_switching_repositories(self):
        Path(self.repo, 'a.txt').write_text('repo a changes\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        repo_b = Path(self.repo, 'nested-repo')
        repo_b.mkdir()
        _git(str(repo_b), 'init', '-b', 'main')
        Path(repo_b, 'b.txt').write_text('repo b changes\n', encoding='utf-8')
        _git(str(repo_b), 'add', 'b.txt')
        host = SimpleNamespace(get_git_llm_config=lambda: {
            'api_base': 'https://example.test/v1', 'model': 'test'})
        widget = self.panel.commit_widget
        started = Event()
        release = Event()
        prompts = []

        def post(*args, **kwargs):
            prompt = kwargs['json']['messages'][1]['content']
            prompts.append(prompt)
            if 'repo a changes' in prompt:
                started.set()
                release.wait(5)
                message = 'fix: old repository'
            else:
                message = 'fix: active repository'
            response = Mock(status_code=200)
            response.json.return_value = {'choices': [{'message': {'content': message}}]}
            return response

        with (patch.object(self.panel, '_find_main_window', return_value=host),
              patch('requests.post', side_effect=post)):
            widget.generate_btn.click()
            deadline = time.monotonic() + 4
            try:
                while not started.is_set() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(.01)
                self.assertTrue(started.is_set())
                self.panel.set_repository(str(repo_b))
                self.assertTrue(widget.generate_btn.isEnabled())
                widget.generate_btn.click()
            finally:
                release.set()
            self._wait_workers()
        self.assertEqual(len(prompts), 2)
        self.assertIn('repo b changes', prompts[1])
        self.assertNotIn('repo a changes', prompts[1])
        self.assertEqual(widget.message_input.toPlainText(), 'fix: active repository')
        diff, error = self.panel._collect_diff_for_message(self.repo)
        self.assertEqual(error, '')
        self.assertIn('repo a changes', diff)
        self.assertNotIn('repo b changes', diff)

    def test_failed_commit_keeps_message(self):
        # 无暂存改动 → git commit 失败
        self.panel.commit_widget.message_input.setPlainText('will fail')
        self.panel._on_commit('will fail')
        self._wait_workers()
        # 失败时不清空用户写的提交信息，按钮恢复可用
        self.assertEqual(self.panel.commit_widget.message_input.toPlainText(),
                         'will fail')
        self.assertTrue(self.panel.commit_widget.commit_btn.isEnabled())

    def test_reentrant_commit_ignored(self):
        with open(os.path.join(self.repo, 'c.txt'), 'w') as f:
            f.write('x\n')
        _git(self.repo, 'add', 'c.txt')
        self.panel._on_commit('first')
        self.panel._on_commit('second')  # 忙碌中重复触发应被忽略
        self._wait_workers()
        self.assertEqual(_git(self.repo, 'log', '-1', '--format=%s'), 'first',
                         msg=f"git errors: {self.git_errors}")
        # 只产生了一个新提交（init + first）
        self.assertEqual(_git(self.repo, 'rev-list', '--count', 'HEAD'), '2')

    def _confirm_history_action(self, action, *args):
        from message_box import MessageBox as QMessageBox

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            action(*args)
            self._wait_workers()

    def _make_revert_conflict(self):
        note = Path(self.repo, 'a.txt')
        note.write_text('first revision\n', encoding='utf-8')
        _git(self.repo, 'commit', '-am', 'Revise notes')
        target = _git(self.repo, 'rev-parse', 'HEAD')
        note.write_text('latest revision\n', encoding='utf-8')
        _git(self.repo, 'commit', '-am', 'Refine notes')
        return target, _git(self.repo, 'rev-parse', 'HEAD')

    def test_revert_creates_inverse_commit_and_refreshes_graph(self):
        note = Path(self.repo, 'a.txt')
        note.write_text('revised notes\n', encoding='utf-8')
        _git(self.repo, 'commit', '-am', 'Revise notes')
        target = _git(self.repo, 'rev-parse', 'HEAD')

        self._confirm_history_action(self.panel._on_revert_commit, target)

        reverted = _git(self.repo, 'rev-parse', 'HEAD')
        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD^'), target)
        self.assertEqual(note.read_text(encoding='utf-8'), 'hello\n')
        self.assertEqual(self.panel.graph_widget._commits[0]['hash'], reverted)
        self.assertEqual(self.git_errors, [])

    def test_revert_aborts_its_own_conflict_and_preserves_other_edits(self):
        journal = Path(self.repo, 'journal.txt')
        journal.write_text('saved journal\n', encoding='utf-8')
        _git(self.repo, 'add', 'journal.txt')
        _git(self.repo, 'commit', '-m', 'Add journal')
        target, head = self._make_revert_conflict()
        journal.write_text('unsaved journal\n', encoding='utf-8')
        untracked = Path(self.repo, 'observations.txt')
        untracked.write_text('unsaved observations\n', encoding='utf-8')

        manager = self.panel.git_manager
        run_git = manager._run_git

        def show_ref_without_root_refs(*args, **kwargs):
            if args == ('show-ref', '--verify', '--hash', 'REVERT_HEAD'):
                return False, 'not a valid ref'
            return run_git(*args, **kwargs)

        with patch.object(manager, '_run_git', side_effect=show_ref_without_root_refs):
            self._confirm_history_action(self.panel._on_revert_commit, target)

        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual((Path(self.repo) / 'a.txt').read_text(encoding='utf-8'), 'latest revision\n')
        self.assertEqual(untracked.read_text(encoding='utf-8'), 'unsaved observations\n')
        self.assertEqual(journal.read_text(encoding='utf-8'), 'unsaved journal\n')
        self.assertEqual(_git(self.repo, 'status', '--porcelain').splitlines(),
                         ['M journal.txt', '?? observations.txt'])
        self.assertFalse((Path(self.repo) / '.git' / 'REVERT_HEAD').exists())
        self.assertIn('Revise notes', self.git_errors[-1])
        self.assertNotIn('git revert --continue', self.git_errors[-1])

    def test_revert_recovers_a_conflict_in_a_reftable_repository(self):
        import tempfile
        from i18n import t

        alternate = tempfile.TemporaryDirectory(prefix='reftable-revert-')
        self.addCleanup(alternate.cleanup)
        init = subprocess.run(['git', 'init', '-b', 'main', '--ref-format=reftable', alternate.name],
                              capture_output=True, text=True, env={**os.environ, 'LC_ALL': 'C'})
        if init.returncode and 'unknown option' in init.stderr:
            self.skipTest('Installed Git does not support reftable')
        self.assertEqual(init.returncode, 0, init.stderr)

        self.repo = alternate.name
        _git(self.repo, 'config', 'user.name', 'Example')
        _git(self.repo, 'config', 'user.email', 'example@example.invalid')
        _git(self.repo, 'config', 'commit.gpgsign', 'false')
        note = Path(self.repo, 'a.txt')
        note.write_text('hello\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        _git(self.repo, 'commit', '-m', 'Initial notes')
        target, head = self._make_revert_conflict()
        _git(self.repo, 'tag', 'REVERT_HEAD')
        self.panel.set_repository(self.repo)
        self._wait_workers()

        self._confirm_history_action(self.panel._on_revert_commit, target)

        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(_git(self.repo, 'status', '--porcelain'), '')
        self.assertEqual(note.read_text(encoding='utf-8'), 'latest revision\n')
        self.assertIn(t("git_mgr.revert_rolled_back", error='').strip(), self.git_errors[-1])
        with self.assertRaises(subprocess.CalledProcessError):
            _git(self.repo, 'show-ref', '--verify', '--hash', 'REVERT_HEAD')

    def test_revert_leaves_existing_revert_and_staged_resolution_alone(self):
        from i18n import t

        target, head = self._make_revert_conflict()
        with self.assertRaises(subprocess.CalledProcessError):
            _git(self.repo, 'revert', '--no-edit', target)
        note = Path(self.repo, 'a.txt')
        note.write_text('resolved notes\n', encoding='utf-8')
        _git(self.repo, 'add', 'a.txt')
        staged = _git(self.repo, 'diff', '--cached')

        self._confirm_history_action(self.panel._on_revert_commit, head)

        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(_git(self.repo, 'rev-parse', 'REVERT_HEAD'), target)
        self.assertEqual(_git(self.repo, 'diff', '--cached'), staged)
        self.assertIn(t("git_mgr.revert_in_progress"), self.git_errors[-1])

    def test_revert_reports_abort_failure_with_the_original_conflict(self):
        from i18n import t

        target, head = self._make_revert_conflict()
        manager = self.panel.git_manager
        run_git = manager._run_git
        original_errors = []
        abort_errors = []
        lock = Path(self.repo) / '.git' / 'index.lock'

        def block_abort(*args, **kwargs):
            if args == ('revert', '--abort'):
                lock.touch()
            result = run_git(*args, **kwargs)
            if args[:2] == ('revert', '--no-edit'):
                self.assertFalse(result[0])
                original_errors.append(result[1])
            if args == ('revert', '--abort'):
                self.assertFalse(result[0])
                abort_errors.append(result[1])
            return result

        try:
            with patch.object(manager, '_run_git', side_effect=block_abort), \
                    patch('git_manager._lock_retry_delays', return_value=()):
                self._confirm_history_action(self.panel._on_revert_commit, target)
        finally:
            lock.unlink(missing_ok=True)

        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(_git(self.repo, 'rev-parse', 'REVERT_HEAD'), target)
        self.assertEqual(manager.get_conflict_files(), ['a.txt'])
        message = self.git_errors[-1]
        self.assertIn(original_errors[0], message)
        self.assertIn(abort_errors[0], message)
        self.assertIn('index.lock', abort_errors[0])
        self.assertIn('git status', message)
        self.assertIn(t("git_mgr.revert_failed", error=''), message)

    def test_reset_reports_git_rejection_and_leaves_the_in_progress_revert(self):
        from i18n import t

        target, head = self._make_revert_conflict()
        with self.assertRaises(subprocess.CalledProcessError):
            _git(self.repo, 'revert', '--no-edit', target)
        with self.assertRaises(subprocess.CalledProcessError) as direct:
            _git(self.repo, 'reset', '--soft', target)
        conflicts = _git(self.repo, 'ls-files', '--unmerged')
        note = Path(self.repo, 'a.txt')
        before = note.read_bytes()

        self._confirm_history_action(self.panel._on_reset_commit, target, 'soft')

        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(_git(self.repo, 'rev-parse', 'REVERT_HEAD'), target)
        self.assertEqual(_git(self.repo, 'ls-files', '--unmerged'), conflicts)
        self.assertEqual(note.read_bytes(), before)
        self.assertEqual(self.git_errors, [t("git_mgr.reset_failed", error=direct.exception.stderr.strip())])

    def test_hard_reset_reports_an_index_lock_and_keeps_local_edits(self):
        from i18n import t

        target = _git(self.repo, 'rev-parse', 'HEAD')
        note = Path(self.repo, 'a.txt')
        note.write_text('updated notes\n', encoding='utf-8')
        _git(self.repo, 'commit', '-am', 'Update notes')
        head = _git(self.repo, 'rev-parse', 'HEAD')
        note.write_text('unsaved notes\n', encoding='utf-8')
        lock = Path(self.repo) / '.git' / 'index.lock'
        lock.touch()
        try:
            with patch('git_manager._lock_retry_delays', return_value=()):
                self._confirm_history_action(self.panel._on_reset_commit, target, 'hard')
            self.assertTrue(lock.exists())
            self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), head)
            self.assertEqual(note.read_text(encoding='utf-8'), 'unsaved notes\n')
            self.assertIn(t("git_mgr.reset_failed", error=''), self.git_errors[-1])
            self.assertIn('index.lock', self.git_errors[-1])
        finally:
            lock.unlink()

    def test_successful_resets_preserve_each_modes_index_and_worktree_semantics(self):
        target = _git(self.repo, 'rev-parse', 'HEAD')
        note = Path(self.repo, 'a.txt')
        note.write_text('updated notes\n', encoding='utf-8')
        _git(self.repo, 'commit', '-am', 'Update notes')
        source = _git(self.repo, 'rev-parse', 'HEAD')

        for mode, status, content in (
            ('soft', 'M  a.txt', 'updated notes\n'),
            ('mixed', 'M a.txt', 'updated notes\n'),
            ('hard', '', 'hello\n'),
        ):
            with self.subTest(mode=mode):
                _git(self.repo, 'reset', '--hard', source)
                self._confirm_history_action(self.panel._on_reset_commit, target, mode)
                self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), target)
                self.assertEqual(_git(self.repo, 'status', '--porcelain'), status)
                self.assertEqual(note.read_text(encoding='utf-8'), content)
                self.assertEqual(self.panel.graph_widget._commits[0]['hash'], target)
        self.assertEqual(self.git_errors, [])

    def test_checkout_runs_in_background(self):
        _git(self.repo, 'branch', 'feature')
        self.panel._on_ref_changed('local', 'feature')
        self.assertTrue(self.panel._checkout_running)

        self._wait_workers()
        self.assertEqual(_git(self.repo, 'rev-parse', '--abbrev-ref', 'HEAD'),
                         'feature')
        self.assertFalse(self.panel._checkout_running)

    def test_branch_picker_requires_confirmation_and_filters_refs(self):
        from PyQt6.QtCore import QPoint, QPointF, Qt
        from PyQt6.QtGui import QWheelEvent
        from PyQt6.QtTest import QTest
        from git_manager import GitBranch
        from git_widget import GitHeaderWidget

        header = GitHeaderWidget()
        self.addCleanup(header.close)
        self.addCleanup(header.branch_combo.hidePopup)
        branches = [GitBranch('main', True, False), GitBranch('notes/spring', False, False)]
        branches.extend(GitBranch(f'archive/notes-{index:02}', False, False) for index in range(30))
        branches.append(GitBranch('upstream/notes/spring', False, True))
        header.update_branches(branches, ('local', 'main'), ['edition-one'])
        switches = []
        header.ref_changed.connect(lambda kind, name: switches.append((kind, name)))
        header.show()
        selector = header.branch_combo
        selector.setFocus()
        self.app.processEvents()

        def wheel(widget, delta):
            pos = QPoint(12, 12)
            event = QWheelEvent(QPointF(pos), QPointF(widget.mapToGlobal(pos)),
                                QPoint(), QPoint(0, delta), Qt.MouseButton.NoButton,
                                Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
            self.app.sendEvent(widget, event)

        wheel(selector, -120)
        self.assertEqual(selector.currentText(), 'main')
        self.assertEqual(switches, [])
        QTest.keyClick(selector, Qt.Key.Key_Down)
        self.assertTrue(selector.picker.isVisible())
        bar = selector.picker.verticalScrollBar()
        wheel(selector.picker.viewport(), -120)
        self.app.processEvents()
        self.assertGreater(bar.value(), 0)
        self.assertEqual(switches, [])

        QTest.keyClicks(selector._search, 'SPRING')
        self.assertEqual(selector.picker.model().rowCount(), 2)
        QTest.keyClick(selector._search, Qt.Key.Key_Down)
        self.assertEqual(switches, [])
        QTest.keyClick(selector._search, Qt.Key.Key_Return)
        self.assertEqual(switches, [('remote', 'upstream/notes/spring')])
        self.assertFalse(selector.picker.isVisible())
        self.assertEqual(selector.currentText(), 'main')

        QTest.mouseClick(selector, Qt.MouseButton.LeftButton, pos=selector.rect().center())
        self.assertTrue(selector.picker.isVisible())
        QTest.keyClicks(selector._search, 'edition-one')
        target = selector.picker.model().index(0, 0)
        position = selector.picker.visualRect(target).center()
        QTest.mouseClick(selector.picker.viewport(), Qt.MouseButton.RightButton, pos=position)
        self.assertEqual(len(switches), 1)
        QTest.mouseClick(selector.picker.viewport(), Qt.MouseButton.LeftButton, pos=position)
        self.assertEqual(switches[-1], ('tag', 'edition-one'))
        selector.showPopup()
        QTest.keyClick(selector._search, Qt.Key.Key_Escape)
        self.assertFalse(selector.picker.isVisible())
        self.assertEqual(len(switches), 2)

    def test_switch_selector_recovers_overwritten_changes_via_stash_menu(self):
        from i18n import t

        note = Path(self.repo, 'a.txt')
        _git(self.repo, 'checkout', '-b', 'field-notes')
        note.write_text('field version\n', encoding='utf-8')
        _git(self.repo, 'commit', '-am', 'Edit field notes')
        _git(self.repo, 'checkout', 'main')
        note.write_text('unsaved notes\n', encoding='utf-8')
        spare = Path(self.repo, 'observations.txt')
        spare.write_text('new observations\n', encoding='utf-8')
        self.panel.refresh()
        self._wait_workers()

        selector = self.panel.header.branch_combo
        self.assertEqual(selector.accessibleName(), t("git.switch_branch"))
        selector.activated.emit(selector.findText('field-notes'))
        self._wait_workers()
        self.assertEqual(selector.currentText(), 'main')
        self.assertEqual(note.read_text(encoding='utf-8'), 'unsaved notes\n')
        self.assertEqual(_git(self.repo, 'stash', 'list'), '')
        self.assertIn("would be overwritten by checkout:", self.git_errors[-1])
        self.assertIsNotNone(self.panel._checkout_retry)

        def select_retry(menu, _pos):
            action = next(a for a in menu.actions()
                          if a.text() == t("git.stash_and_retry", ref="field-notes"))
            action.trigger()

        with patch('git_widget.QMenu.exec', new=select_retry), \
                patch('git_widget.QInputDialog.getText', return_value=('Save notes', True)):
            self.panel._on_stash_clicked()
        self._wait_workers()
        self.assertEqual(selector.currentText(), 'field-notes')
        self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'field-notes')
        self.assertEqual(note.read_text(encoding='utf-8'), 'field version\n')
        self.assertFalse(spare.exists())
        self.assertIn('Save notes', _git(self.repo, 'stash', 'list'))
        self.assertIn('observations.txt', _git(self.repo, 'stash', 'show', '-u', '--name-only'))

    def test_remote_checkout_and_panel_sync_follow_the_selected_upstream(self):
        from i18n import t

        origin = Path(self.repo, 'origin.git')
        upstream = Path(self.repo, 'upstream.git')
        _git(self.repo, 'init', '--bare', str(origin))
        _git(self.repo, 'init', '--bare', str(upstream))
        _git(self.repo, 'remote', 'add', 'origin', str(origin))
        _git(self.repo, 'remote', 'add', 'upstream', str(upstream))
        for remote in ('origin', 'upstream'):
            _git(self.repo, 'push', remote, 'main:refs/heads/field-notes')
        _git(self.repo, 'branch', '--track', 'field-notes', 'origin/field-notes')

        def select_remote(name):
            selector = self.panel.header.branch_combo
            index = selector.findText(t("git.remote_branch_option", ref=name))
            self.assertGreaterEqual(index, 0)
            selector.activated.emit(index)
            self._wait_workers()

        self.panel._on_refresh_clicked()
        self._wait_workers()
        select_remote('upstream/field-notes')
        local_branch = _git(self.repo, 'branch', '--show-current')
        self.assertEqual(local_branch, 'upstream-field-notes', self.git_errors)
        self.assertEqual(_git(self.repo, 'rev-parse', '--abbrev-ref', '@{upstream}'),
                         'upstream/field-notes')
        self.assertEqual(_git(self.repo, 'config', 'branch.field-notes.remote'), 'origin')

        # Different local and upstream branch names must still push to field-notes.
        old_origin = _git(str(origin), 'rev-parse', 'refs/heads/field-notes')
        _git(self.repo, 'commit', '--allow-empty', '-m', 'Record new observations')
        self.panel.commit_widget.push_btn.click()
        self._wait_workers()
        head = _git(self.repo, 'rev-parse', 'HEAD')
        self.assertEqual(_git(str(upstream), 'rev-parse', 'refs/heads/field-notes'), head)
        self.assertEqual(_git(str(origin), 'rev-parse', 'refs/heads/field-notes'), old_origin)

        peer = Path(self.repo, 'peer')
        _git(self.repo, 'clone', '-b', 'field-notes', str(upstream), str(peer))
        _git(str(peer), 'commit', '--allow-empty', '-m', 'Add peer observations')
        _git(str(peer), 'push', 'origin', 'field-notes')
        self.panel.commit_widget.pull_btn.click()
        self._wait_workers()
        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), _git(str(peer), 'rev-parse', 'HEAD'))

        select_remote('origin/field-notes')
        self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'field-notes')
        select_remote('upstream/field-notes')
        self.assertEqual(_git(self.repo, 'branch', '--show-current'), local_branch)
        self.assertEqual(self.git_errors, [])

    def test_first_push_confirms_remote_then_pushes_to_that_upstream(self):
        from i18n import t

        origin = Path(self.repo, 'origin.git')
        archive = Path(self.repo, 'archive.git')
        for name, path in [('origin', origin), ('archive', archive)]:
            _git(self.repo, 'init', '--bare', str(path))
            _git(self.repo, 'remote', 'add', name, str(path))
        _git(self.repo, 'switch', '-c', 'field-notes')
        self.panel.refresh()
        self._wait_workers()

        commit = self.panel.commit_widget
        button = commit.push_btn
        publish_label = '↑ ' + t('git.publish_branch')
        push_label = '↑ ' + t('git.push_action')
        self.assertEqual(button.text(), publish_label)

        with patch('git_widget.QInputDialog.getItem', return_value=('origin', False)) as choose:
            button.click()
            self._wait_workers()
        args = choose.call_args.args
        self.assertIn('field-notes', args[2])
        self.assertEqual(set(args[3]), {'origin', 'archive'})
        self.assertEqual(args[3][args[4]], 'origin')
        self.assertEqual(_git(str(origin), 'for-each-ref', 'refs/heads'), '')
        self.assertEqual(_git(str(archive), 'for-each-ref', 'refs/heads'), '')
        self.assertEqual(button.text(), publish_label)

        with patch('git_widget.QInputDialog.getItem', return_value=('archive', True)):
            button.click()
            self._wait_workers()
        self.assertEqual(self.git_errors, [])
        self.assertEqual(_git(self.repo, 'config', 'branch.field-notes.remote'), 'archive')
        self.assertEqual(_git(self.repo, 'config', 'branch.field-notes.merge'), 'refs/heads/field-notes')
        self.assertEqual(button.text(), push_label)
        self.assertEqual(_git(str(archive), 'rev-parse', 'refs/heads/field-notes'),
                         _git(self.repo, 'rev-parse', 'HEAD'))

        _git(self.repo, 'commit', '--allow-empty', '-m', 'Add more notes')
        self.panel.refresh()
        self._wait_workers()
        self.assertEqual(button.text(), push_label + ' (1)')
        with patch('git_widget.QInputDialog.getItem') as choose_again:
            button.click()
            self._wait_workers()
        choose_again.assert_not_called()
        self.assertEqual(_git(str(archive), 'rev-parse', 'refs/heads/field-notes'),
                         _git(self.repo, 'rev-parse', 'HEAD'))
        self.assertEqual(_git(str(origin), 'for-each-ref', 'refs/heads'), '')
        self.assertEqual(button.text(), push_label)

    def test_publish_does_not_push_if_head_changed_during_confirmation(self):
        from i18n import t

        remote = Path(self.repo, 'archive.git')
        _git(self.repo, 'init', '--bare', str(remote))
        _git(self.repo, 'remote', 'add', 'archive', str(remote))
        _git(self.repo, 'branch', 'field-notes')

        def switch_while_confirming(*args):
            _git(self.repo, 'switch', 'field-notes')
            return 'archive', True

        with patch('git_widget.QInputDialog.getItem', side_effect=switch_while_confirming):
            self.panel.commit_widget.push_btn.click()
            self._wait_workers()
        self.assertIn(t('git.push_branch_changed'), self.git_errors[-1])
        self.assertEqual(_git(str(remote), 'for-each-ref', 'refs/heads'), '')
        self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'field-notes')
        self.assertEqual(self.panel.commit_widget.push_btn.text(), '↑ ' + t('git.publish_branch'))

    def test_rejected_publish_keeps_the_branch_untracked(self):
        from i18n import t

        remote = Path(self.repo, 'archive.git')
        _git(self.repo, 'init', '--bare', str(remote))
        _git(self.repo, 'remote', 'add', 'archive', str(remote))
        _git(self.repo, 'switch', '-c', 'field-notes')
        _git(self.repo, 'commit', '--allow-empty', '-m', 'Published notes')
        _git(self.repo, 'push', 'archive', 'field-notes')
        original = _git(str(remote), 'rev-parse', 'refs/heads/field-notes')
        _git(self.repo, 'reset', '--hard', 'main')
        _git(self.repo, 'commit', '--allow-empty', '-m', 'Independent notes')
        self.panel.refresh()
        self._wait_workers()

        with patch('git_widget.QInputDialog.getItem', return_value=('archive', True)):
            self.panel.commit_widget.push_btn.click()
            self._wait_workers()
        self.assertTrue(self.git_errors)
        self.assertEqual(_git(str(remote), 'rev-parse', 'refs/heads/field-notes'), original)
        self.assertNotIn('branch.field-notes.remote', _git(self.repo, 'config', '--local', '--list'))
        self.assertEqual(self.panel.commit_widget.push_btn.text(), '↑ ' + t('git.publish_branch'))

    def test_publish_without_remote_reports_how_to_proceed(self):
        from i18n import t

        with patch('git_widget.QInputDialog.getItem') as choose:
            self.panel.commit_widget.push_btn.click()
            self._wait_workers()
        choose.assert_not_called()
        self.assertIn(t('git.publish_no_remote'), self.git_errors[-1])
        self.assertTrue(self.panel.commit_widget.push_btn.isEnabled())

    def test_discard_finishes_before_checkout_in_another_panel(self):
        from message_box import MessageBox as QMessageBox
        from git_widget import GitPanel

        _git(self.repo, 'branch', 'field-notes')
        note = Path(self.repo, 'a.txt')
        note.write_text('unsaved main notes\n', encoding='utf-8')
        other = GitPanel()
        try:
            other.set_repository(self.repo)
            entered, release, switch_started = Event(), Event(), Event()
            manager = self.panel.git_manager
            run_git = manager._run_git
            checkout = other.git_manager.try_checkout_ref

            def delayed_discard(*args, **kwargs):
                if args == ('checkout', '--', 'a.txt'):
                    entered.set()
                    assert release.wait(5)
                return run_git(*args, **kwargs)

            def record_checkout(*args, **kwargs):
                switch_started.set()
                return checkout(*args, **kwargs)

            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                    patch.object(manager, '_run_git', side_effect=delayed_discard), \
                    patch.object(other.git_manager, 'try_checkout_ref', side_effect=record_checkout):
                try:
                    self.panel._on_discard_file('a.txt')
                    self.assertTrue(entered.wait(5))
                    other._on_ref_changed('local', 'field-notes')
                    self.assertFalse(switch_started.wait(0.2))
                    self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'main')
                finally:
                    release.set()
                self._wait_workers()
                deadline = time.monotonic() + 5
                while other._checkout_running and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
            self.assertFalse(other._checkout_running)
            self.assertTrue(switch_started.is_set())
            self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'field-notes')
            self.assertEqual(note.read_text(encoding='utf-8'), 'hello\n')
        finally:
            # On Windows a Git subprocess can keep the shared temporary worktree open.
            other.shutdown()
            other.deleteLater()

    def test_conflict_resolution_and_merge_commit_finish_before_checkout(self):
        from message_box import MessageBox as QMessageBox

        note = Path(self.repo, 'a.txt')
        _git(self.repo, 'branch', 'field-notes')
        _git(self.repo, 'switch', '-c', 'incoming')
        note.write_text('incoming notes\n', encoding='utf-8')
        _git(self.repo, 'commit', '-am', 'Add incoming notes')
        _git(self.repo, 'switch', 'main')
        note.write_text('main notes\n', encoding='utf-8')
        _git(self.repo, 'commit', '-am', 'Add main notes')
        with self.assertRaises(subprocess.CalledProcessError):
            _git(self.repo, 'merge', 'incoming')
        self.panel.refresh()
        self._wait_workers()

        manager = self.panel.git_manager
        run_git = manager._run_git
        entered, release = Event(), Event()

        def delayed_stage(*args, **kwargs):
            if args == ('add', '--', 'a.txt'):
                entered.set()
                assert release.wait(5)
            return run_git(*args, **kwargs)

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                patch.object(manager, '_run_git', side_effect=delayed_stage):
            try:
                self.panel._on_resolve_conflict('a.txt', 'theirs')
                self.assertTrue(entered.wait(5))
                self.panel._on_commit('Merge incoming notes')
                self.panel._on_ref_changed('local', 'field-notes')
                self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'main')
            finally:
                release.set()
            self._wait_workers()

        self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'field-notes')
        self.assertEqual(_git(self.repo, 'show', 'refs/heads/main:a.txt'), 'incoming notes')
        self.assertEqual(_git(self.repo, 'log', '-1', '--format=%s', 'refs/heads/main'),
                         'Merge incoming notes')
        self.assertEqual(note.read_text(encoding='utf-8'), 'hello\n')
        self.assertEqual(self.git_errors, [])

    def test_queued_discard_rechecks_head_after_external_switch(self):
        from i18n import t
        from message_box import MessageBox as QMessageBox

        _git(self.repo, 'branch', 'field-notes')
        entered, release = Event(), Event()
        note = Path(self.repo, 'a.txt')

        def wait_for_release():
            entered.set()
            return release.wait(5)

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            try:
                self.panel._queue_index_operation(wait_for_release, 'test')
                self.assertTrue(entered.wait(5))
                self.panel._on_discard_file('a.txt')
                _git(self.repo, 'switch', 'field-notes')
                note.write_text('new field notes\n', encoding='utf-8')
            finally:
                release.set()
            self._wait_workers()
        self.assertIn(t("git.operation_head_changed"), self.git_errors)
        self.assertEqual(note.read_text(encoding='utf-8'), 'new field notes\n')

    def test_discard_retry_does_not_cross_a_terminal_branch_switch(self):
        from i18n import t
        from message_box import MessageBox as QMessageBox

        _git(self.repo, 'branch', 'field-notes')
        manager = self.panel.git_manager
        note = Path(self.repo, 'a.txt')
        note.write_text('unfinished notes\n', encoding='utf-8')
        index_lock = Path(self.repo) / '.git' / 'index.lock'
        index_lock.touch()
        rejected, release = Event(), Event()
        run_once = manager._run_git_once

        def delay_after_lock_failure(args, *rest, **kwargs):
            result = run_once(args, *rest, **kwargs)
            if args == ['checkout', '--', 'a.txt'] and not result[0] and 'index.lock' in result[1]:
                rejected.set()
                assert release.wait(5)
            return result

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                patch.object(manager, '_run_git_once', side_effect=delay_after_lock_failure):
            try:
                self.panel._on_discard_file('a.txt')
                self.assertTrue(rejected.wait(5))
                index_lock.unlink()
                _git(self.repo, 'switch', 'field-notes')
                note.write_text('new field notes\n', encoding='utf-8')
            finally:
                index_lock.unlink(missing_ok=True)
                release.set()
            self._wait_workers()

        self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'field-notes')
        self.assertEqual(note.read_text(encoding='utf-8'), 'new field notes\n')
        self.assertEqual(self.git_errors, [
            t("git_mgr.discard_failed", error=t("git.operation_head_changed")),
        ])

    def test_light_refresh_updates_external_head_and_upstream(self):
        import tempfile
        from i18n import t

        remote_dir = tempfile.TemporaryDirectory(prefix='external_git_remote_')
        self.addCleanup(remote_dir.cleanup)
        remote = Path(remote_dir.name, 'archive.git')
        _git(self.repo, 'init', '--bare', str(remote))
        _git(self.repo, 'remote', 'add', 'archive', str(remote))
        _git(self.repo, 'push', '-u', 'archive', 'main')
        _git(self.repo, 'branch', 'field-notes')
        self.panel.show()
        manager = self.panel.git_manager
        manager._stop_watching()
        self.panel.refresh()
        self._wait_workers()
        button = self.panel.commit_widget.push_btn
        selector = self.panel.header.branch_combo
        invalidations = []
        self.panel.worktree_context_invalidated.connect(lambda: invalidations.append(True))

        def refresh_status():
            self.panel._refresh_status()
            self._wait_workers()

        self.assertEqual(button.text(), '↑ ' + t("git.push_action"))
        _git(self.repo, 'switch', 'field-notes')
        refresh_status()
        self.assertEqual(selector.currentText(), 'field-notes')
        self.assertEqual(button.text(), '↑ ' + t("git.publish_branch"))
        self.assertTrue(any('HEAD -> field-notes' in row['refs']
                            for row in self.panel.graph_widget._commits))

        self.assertEqual(len(invalidations), 1)
        _git(self.repo, 'push', '-u', 'archive', 'field-notes')
        refresh_status()
        self.assertEqual(button.text(), '↑ ' + t("git.push_action"))
        self.assertTrue(any('archive/field-notes' in row['refs']
                            for row in self.panel.graph_widget._commits))

        self.assertEqual(len(invalidations), 1)
        _git(self.repo, 'config', 'status.aheadBehind', 'false')
        _git(self.repo, 'commit', '--allow-empty', '-m', 'Collect next observations')
        new_head = _git(self.repo, 'rev-parse', 'HEAD')
        refresh_status()
        self.assertEqual(self.panel.graph_widget._commits[0]['hash'], new_head)
        self.assertEqual(button.text(), '↑ ' + t("git.push_action") + ' (1)')

        peer = Path(remote_dir.name, 'peer')
        _git(self.repo, 'clone', '-b', 'field-notes', str(remote), str(peer))
        _git(str(peer), 'commit', '--allow-empty', '-m', 'Add remote observations')
        _git(str(peer), 'push', 'origin', 'field-notes')
        _git(self.repo, 'fetch', 'archive')
        refresh_status()
        peer_head = _git(str(peer), 'rev-parse', 'HEAD')
        self.assertTrue(any(row['hash'] == peer_head and 'archive/field-notes' in row['refs']
                            for row in self.panel.graph_widget._commits))
        self.assertEqual(self.panel.commit_widget.pull_btn.text(), '↓ ' + t("git.pull_action") + ' (1)')

        _git(str(peer), 'reset', '--hard', 'HEAD^')
        _git(str(peer), 'commit', '--allow-empty', '-m', 'Replace remote observations')
        replacement = _git(str(peer), 'rev-parse', 'HEAD')
        _git(str(peer), 'push', '--force-with-lease', 'origin', 'field-notes')
        _git(self.repo, 'fetch', 'archive')
        refresh_status()
        self.assertTrue(any(row['hash'] == replacement and 'archive/field-notes' in row['refs']
                            for row in self.panel.graph_widget._commits))
        self.assertFalse(any(row['hash'] == peer_head for row in self.panel.graph_widget._commits))
        self.assertEqual(button.text(), '↑ ' + t("git.push_action") + ' (1)')
        self.assertEqual(self.panel.commit_widget.pull_btn.text(), '↓ ' + t("git.pull_action") + ' (1)')

        with patch.object(manager, 'get_log', wraps=manager.get_log) as log:
            (Path(self.repo) / 'a.txt').write_text('a working edit\n', encoding='utf-8')
            refresh_status()
            log.assert_not_called()
        self.assertEqual(self.panel.changes_widget.unstaged_layout.count(), 1)

        _git(self.repo, 'reset', '--hard', replacement)
        refresh_status()
        self.assertTrue(any('archive/field-notes' in row['refs']
                            for row in self.panel.graph_widget._commits))
        _git(str(peer), 'push', 'origin', 'HEAD:refs/heads/calibration')
        _git(self.repo, 'fetch', 'archive')
        refresh_status()
        self.assertTrue(any('archive/calibration' in row['refs']
                            for row in self.panel.graph_widget._commits))
        _git(str(peer), 'push', 'origin', '--delete', 'calibration')
        _git(self.repo, 'fetch', '--prune', 'archive')
        refresh_status()
        self.assertFalse(any('archive/calibration' in row['refs']
                             for row in self.panel.graph_widget._commits))
        _git(str(peer), 'push', 'origin', '--delete', 'field-notes')
        _git(self.repo, 'fetch', '--prune', 'archive')
        refresh_status()
        self.assertFalse(any('archive/field-notes' in row['refs']
                             for row in self.panel.graph_widget._commits))
        self.assertEqual(button.text(), '↑ ' + t("git.push_action"))
        self.assertEqual(self.git_errors, [])

    def test_stash_action_never_uses_a_replaced_list_entry(self):
        from git_widget import _StashDialog
        from i18n import t

        note = Path(self.repo, 'a.txt')
        note.write_text('first observations\n', encoding='utf-8')
        _git(self.repo, 'stash', 'push', '-m', 'First notes')
        dialog = _StashDialog(self.panel)
        self._wait_workers()
        dialog.list_widget.setCurrentRow(0)

        note.write_text('next observations\n', encoding='utf-8')
        _git(self.repo, 'stash', 'push', '-m', 'Next notes')
        dialog.do_op('pop')
        self._wait_workers()
        self.assertIn(t("git.operation_stash_changed"), self.git_errors)
        self.assertEqual(note.read_text(encoding='utf-8'), 'hello\n')
        self.assertEqual(len(_git(self.repo, 'stash', 'list').splitlines()), 2)

    def test_checkout_waits_for_the_preceding_stage_and_commit(self):
        manager = self.panel.git_manager
        _git(self.repo, 'branch', 'field-notes')
        Path(self.repo, 'a.txt').write_text('edited notes\n', encoding='utf-8')
        entered, release = Event(), Event()
        stage_all = manager.stage_all

        def blocked_stage():
            entered.set()
            return release.wait(5) and stage_all()

        with patch.object(manager, 'stage_all', side_effect=blocked_stage):
            try:
                self.panel._on_stage_all()
                self.assertTrue(entered.wait(5))
                self.panel._on_commit('Save edited notes')
                self.panel._on_ref_changed('local', 'field-notes')
                self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'main')
            finally:
                release.set()
            self._wait_workers()
        self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'field-notes')
        self.assertEqual(_git(self.repo, 'log', '-1', '--format=%s', 'main'), 'Save edited notes')
        self.assertEqual(_git(self.repo, 'log', '-1', '--format=%s', 'field-notes'), 'init')

    def test_commit_graph_creates_branch_at_revision_and_can_detach_at_a_tag(self):
        from PyQt6.QtCore import QPoint
        from PyQt6.QtGui import QContextMenuEvent
        from i18n import t

        first_commit = _git(self.repo, 'rev-parse', 'HEAD')
        _git(self.repo, 'tag', 'first-draft')
        Path(self.repo, 'a.txt').write_text('latest notes\n', encoding='utf-8')
        _git(self.repo, 'commit', '-am', 'Update notes')
        latest_commit = _git(self.repo, 'rev-parse', 'HEAD')
        _git(self.repo, 'tag', 'main')
        self.panel.refresh()
        self._wait_workers()

        def choose_commit_action(commit_hash, action_key):
            canvas = self.panel.graph_widget._canvas
            row = next(i for i, data in enumerate(canvas._rows)
                       if data['commit']['hash'] == commit_hash)
            pos = QPoint(8, row * canvas._row_h + 2)
            event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, pos)

            def select_action(menu, _pos):
                return next(action for action in menu.actions() if action.text() == t(action_key))

            with patch('git_widget.QMenu.exec', new=select_action):
                canvas.contextMenuEvent(event)
            self._wait_workers()

        with patch('git_widget.QInputDialog.getText', return_value=('revise-draft', True)) as dialog:
            choose_commit_action(first_commit, 'git.ctx_create_branch')
        self.assertIn(first_commit[:7], dialog.call_args.args[2])
        self.assertEqual(_git(self.repo, 'branch', '--show-current'), 'revise-draft')
        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), first_commit)
        self.assertEqual(_git(self.repo, 'rev-parse', 'refs/heads/main'), latest_commit)

        choose_commit_action(first_commit, 'git.ctx_checkout_commit')
        selector = self.panel.header.branch_combo
        self.assertEqual(_git(self.repo, 'branch', '--show-current'), '')
        self.assertEqual(selector.currentText(), t('git.detached_head', ref='first-draft'))
        selector.activated.emit(selector.findText('main'))
        self._wait_workers()
        self.assertEqual(_git(self.repo, 'rev-parse', 'HEAD'), latest_commit)
        self.assertEqual(selector.currentText(), 'main')
        self.assertEqual(self.git_errors, [])

    def test_checkout_same_ref_is_noop(self):
        self.panel._on_ref_changed('local', 'main')  # 已在 main 上
        self.assertFalse(self.panel._checkout_running)


if __name__ == '__main__':
    unittest.main()
