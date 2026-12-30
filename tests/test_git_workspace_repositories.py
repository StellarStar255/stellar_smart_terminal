"""Repository selection through the Git sidebar and Explorer, using local Git remotes."""
import os
import subprocess
import time
from threading import Event

import pytest

from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication
from message_box import MessageBox as QMessageBox

from git_manager import GitManager
from git_repository_picker import GitRepositoryPicker
from i18n import t


def git(directory, *args):
    return subprocess.run(
        ['git', '-C', str(directory), *map(str, args)], check=True,
        capture_output=True, text=True, timeout=10,
    ).stdout.strip()


def init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, 'init', '-b', 'main')
    git(path, 'config', 'user.name', 'Example Author')
    git(path, 'config', 'user.email', 'author@example.invalid')
    git(path, 'config', 'commit.gpgsign', 'false')
    (path / 'notes.txt').write_text(path.name + '\n', encoding='utf-8')
    git(path, 'add', 'notes.txt')
    git(path, 'commit', '-m', path.name)


def until(predicate):
    deadline = time.monotonic() + 10
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert predicate()


@pytest.fixture(scope='module')
def app():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, monkeypatch):
    import app_config
    from main_window import MainWindow
    messages = []
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args: messages.append(args[2]))
    app_config.update_config({'git_panel_visible': False, 'file_sidebar_open': False, 'explorer_panel_visible': False}, description='test')
    win = MainWindow()
    win.show()
    yield win
    win._force_closing = True
    app.sendEvent(win, QCloseEvent())
    win.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not messages


def choose(picker, path):
    index = picker.findData(str(path))
    assert index >= 0
    picker.setCurrentIndex(index)
    picker.activated.emit(index)


def test_generated_draft_follows_repository_after_external_restage(window, tmp_path, monkeypatch):
    root = tmp_path.resolve() / 'books'
    other = root / 'appendix'
    init_repo(root)
    init_repo(other)
    (root / 'notes.txt').write_text('first edition', encoding='utf-8')
    git(root, 'add', 'notes.txt')
    monkeypatch.setattr(window, 'get_git_llm_config', lambda: {'cli': 'codex'})
    monkeypatch.setattr('local_ai_cli.executable', lambda provider: provider)
    monkeypatch.setattr('local_ai_cli.generate', lambda *args, **kwargs: 'docs: revise notes')
    window.working_dir_combo.setCurrentText(str(root))
    window._apply_working_dir()
    window._toggle_git_panel(selected=str(root))
    picker = window._git_picker
    until(lambda: picker.count() == 2 and picker.currentData() == str(root))
    panel = window.git_panel
    panel.commit_widget.generate_btn.click()
    until(lambda: panel.commit_widget.message_input.toPlainText() == 'docs: revise notes')
    panel.commit_widget.message_input.insertPlainText(' (edited)')
    choose(picker, other)
    until(lambda: str(root) in window._git_drafts)
    assert not window.git_panel.commit_widget.staged_changed
    (root / 'notes.txt').write_text('second edition', encoding='utf-8')
    git(root, 'add', 'notes.txt')
    choose(picker, root)
    until(lambda: window.git_panel.commit_widget.staged_changed)
    assert window.git_panel.commit_widget.message_input.toPlainText() == 'docs: revise notes (edited)'
    choose(picker, other)
    assert not window.git_panel.commit_widget.staged_changed


def test_ignored_child_from_explorer_commit_diff_history_and_local_remotes(window, tmp_path):
    parent = tmp_path.resolve() / 'notebook'
    child = parent / 'appendix'
    init_repo(parent)
    init_repo(child)
    (parent / '.gitignore').write_text('/appendix/\n')
    git(parent, 'add', '.gitignore')
    git(parent, 'commit', '-m', 'Keep appendix independent')
    parent_head = git(parent, 'rev-parse', 'HEAD')
    for repo in (parent, child):
        remote = tmp_path / (repo.name + '.git')
        git(tmp_path, 'init', '--bare', '-b', 'main', remote)
        git(repo, 'remote', 'add', 'origin', remote)
        git(repo, 'push', '-u', 'origin', 'main')
    (child / 'notes.txt').write_text('child edit\n')
    assert git(parent, 'status', '--porcelain') == ''

    window.working_dir_combo.setCurrentText(str(parent))
    window._apply_working_dir()
    window._toggle_explorer_panel()
    explorer = window.explorer_panel
    tree = explorer.tree_view

    def child_index():
        return explorer._proxy.mapFromSource(explorer.model.index(str(child)))

    until(lambda: child_index().isValid() and tree.visualRect(child_index()).isValid())
    menu = explorer._build_context_menu(tree.visualRect(child_index()).center())
    next(a for a in menu.actions() if a.text() == t('git.open_repository')).trigger()
    picker = window._git_picker
    until(lambda: picker.count() == 2 and window.git_panel.changes_widget.unstaged_layout.count() == 1)
    panel = window.git_panel
    assert picker.currentData() == str(child)
    assert picker.toolTip() == str(child)
    assert window._window_cwd == str(parent)
    assert panel.git_manager._repo_path == str(child)
    until(lambda: panel.header.branch_combo.currentText() == 'main')
    panel.changes_widget.view_diff.emit('notes.txt', False)
    until(lambda: window._main_content_stack.currentWidget() is window.git_diff_view)
    assert 'child edit' in window.git_diff_view.right_edit.toPlainText()
    panel.commit_widget.set_message('Child draft')
    picker.showPopup()
    view = picker.view()
    parent_row = picker.model().index(picker.findData(str(parent)), 0)
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(parent_row).center())
    until(lambda: picker.currentData() == str(parent) and not view.isVisible())
    assert window._main_content_stack.currentWidget() is not window.git_diff_view
    assert window.git_diff_view._gm is None
    assert window.git_panel.commit_widget.message_input.toPlainText() == ''
    window.git_panel.commit_widget.set_message('Parent draft')
    choose(picker, child)
    window._toggle_git_panel()
    window._toggle_git_panel()
    assert picker.currentData() == str(child)
    panel = window.git_panel
    assert panel.commit_widget.message_input.toPlainText() == 'Child draft'
    panel.changes_widget.stage_all_btn.click()
    until(lambda: git(child, 'diff', '--cached', '--name-only') == 'notes.txt')
    panel.commit_widget.commit_btn.click()
    until(lambda: git(child, 'log', '-1', '--format=%s') == 'Child draft' and not panel._commit_running)
    until(lambda: panel.graph_widget._commits and panel.graph_widget._commits[0]['hash'] == git(child, 'rev-parse', 'HEAD'))
    panel.commit_widget.push_btn.click()
    child_remote = tmp_path / 'appendix.git'
    until(lambda: git(child_remote, 'rev-parse', 'main') == git(child, 'rev-parse', 'HEAD'))
    peer = tmp_path / 'peer'
    git(tmp_path, 'clone', child_remote, peer)
    git(peer, '-c', 'user.name=Example', '-c', 'user.email=test@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-m', 'Local peer update')
    git(peer, 'push', 'origin', 'main')
    panel.commit_widget.pull_btn.click()
    until(lambda: git(child, 'rev-parse', 'HEAD') == git(peer, 'rev-parse', 'HEAD'))
    choose(picker, parent)
    assert window.git_panel.commit_widget.message_input.toPlainText() == 'Parent draft'
    assert git(parent, 'rev-parse', 'HEAD') == parent_head
    assert git(tmp_path / 'notebook.git', 'rev-parse', 'main') == parent_head
    assert git(parent, 'status', '--porcelain') == ''


def test_pending_stage_never_moves_to_same_named_file_in_sibling(window, tmp_path, monkeypatch):
    directory = tmp_path.resolve()
    first, second = directory / 'north', directory / 'south'
    for repo in (first, second):
        init_repo(repo)
        (repo / 'notes.txt').write_text('changed\n')
    window.working_dir_combo.setCurrentText(str(directory))
    window._apply_working_dir()
    window._toggle_git_panel()
    picker = window._git_picker
    until(lambda: picker.count() == 2)
    assert picker.currentIndex() == -1
    assert window.git_panel.git_manager._repo_path is None
    choose(picker, first)
    started, release = Event(), Event()
    manager = window.git_panel.git_manager
    original_stage = manager.stage_file

    def delayed_stage(path):
        started.set()
        release.wait(5)
        return original_stage(path)

    monkeypatch.setattr(manager, 'stage_file', delayed_stage)
    window.git_panel.changes_widget.stage_file.emit('notes.txt')
    try:
        until(started.is_set)
        choose(picker, second)
        assert window.git_panel.git_manager is not manager
    finally:
        release.set()
    until(lambda: not window._pending_git_panels)
    assert git(first, 'diff', '--cached', '--name-only') == 'notes.txt'
    assert git(second, 'diff', '--cached', '--name-only') == ''
    assert window.git_panel.changes_widget.staged_layout.count() == 0


def test_worktree_deep_manual_selection_and_stale_discovery(app, tmp_path):
    base = tmp_path.resolve()
    original, linked = base / 'a' / 'book', base / 'b' / 'book'
    init_repo(original)
    linked.parent.mkdir()
    git(original, 'worktree', 'add', '-b', 'review', linked)
    assert (linked / '.git').is_file()
    deep = base / 'one' / 'two' / 'three' / 'four'
    init_repo(deep)
    picker = GitRepositoryPicker()
    picker.set_workspace(str(base))
    until(lambda: picker.count() == 2)
    assert {picker.itemText(i) for i in range(2)} == {
        '.' + os.sep + os.path.relpath(p, base) for p in (original, linked)}
    choose(picker, linked)
    manager = GitManager()
    assert manager.set_repository(picker.currentData(), exact=True)
    assert manager.get_current_branch() == 'review'
    manager._stop_watching()
    picker.set_workspace(str(base), selected=str(deep))
    choose(picker, linked)
    assert picker.findData(str(deep)) >= 0
    stale = picker._scan
    picker.set_workspace(str(original))
    picker._apply_scan(stale, [str(linked)])
    assert picker.currentData() == str(original)
    assert picker.findData(str(linked)) < 0
    picker.cancel_scan()
    picker.deleteLater()


def test_removed_nested_metadata_cannot_stage_parent_file(app, tmp_path):
    parent = tmp_path.resolve()
    child = parent / 'leaf'
    init_repo(parent)
    init_repo(child)
    manager = GitManager()
    assert manager.set_repository(str(child), exact=True)
    manager._stop_watching()
    (child / '.git').rename(tmp_path / 'detached-metadata')
    assert not manager.stage_all()
    assert git(parent, 'diff', '--cached', '--name-only') == ''
    assert not manager.set_repository(str(child), exact=True)


def test_late_hunk_result_cannot_replace_diff_of_sibling(window, tmp_path, monkeypatch):
    directory = tmp_path.resolve()
    first, second = directory / 'blue', directory / 'green'
    for repo in (first, second):
        init_repo(repo)
        (repo / 'notes.txt').write_text(repo.name + ' edit\n')
    window.working_dir_combo.setCurrentText(str(directory))
    window._apply_working_dir()
    window._toggle_git_panel()
    picker = window._git_picker
    until(lambda: picker.count() == 2)
    choose(picker, first)
    view = window.git_diff_view
    window.git_panel.changes_widget.view_diff.emit('notes.txt', False)
    until(lambda: view._hunk_patches and view._ctx_path == 'notes.txt')
    manager = view._gm
    started, release = Event(), Event()
    original = manager.apply_patch

    def delayed_apply(*args, **kwargs):
        started.set()
        release.wait(8)
        return original(*args, **kwargs)

    monkeypatch.setattr(manager, 'apply_patch', delayed_apply)
    view._apply_hunk(0)
    try:
        until(started.is_set)
        choose(picker, second)
        window.git_panel.changes_widget.view_diff.emit('notes.txt', False)
        until(lambda: 'green edit' in view.right_edit.toPlainText())
    finally:
        release.set()
    until(lambda: not view._hunk_busy and not window._pending_git_panels)
    assert 'green edit' in view.right_edit.toPlainText()
    assert git(first, 'diff', '--cached', '--name-only') == 'notes.txt'
    assert git(second, 'diff', '--cached', '--name-only') == ''


def test_checkout_waits_for_a_hunk_and_clears_the_old_diff(window, tmp_path, monkeypatch):
    repo = tmp_path.resolve()
    init_repo(repo)
    git(repo, 'branch', 'review')
    (repo / 'notes.txt').write_text('edited notes\n', encoding='utf-8')
    window._open_git_repository(str(repo))
    view = window.git_diff_view
    panel = window.git_panel
    panel.changes_widget.view_diff.emit('notes.txt', False)
    until(lambda: view._hunk_patches and panel.header.branch_combo.findText('review') >= 0)

    started, release = Event(), Event()
    apply_patch = panel.git_manager.apply_patch

    def delayed_apply(*args, **kwargs):
        started.set()
        return release.wait(8) and apply_patch(*args, **kwargs)

    monkeypatch.setattr(panel.git_manager, 'apply_patch', delayed_apply)
    view._apply_hunk(0)
    try:
        until(started.is_set)
        selector = panel.header.branch_combo
        selector.activated.emit(selector.findText('review'))
        assert view._gm is None
        assert window._main_content_stack.currentWidget() is not view
        assert panel._checkout_running
        assert git(repo, 'branch', '--show-current') == 'main'
    finally:
        release.set()
    until(lambda: not panel._checkout_running)
    assert git(repo, 'branch', '--show-current') == 'review'
    assert git(repo, 'diff', '--cached', '--name-only') == 'notes.txt'


def test_stage_and_unstage_hunk_preserve_crlf_and_unicode_separator(window, tmp_path):
    repo = tmp_path.resolve()
    init_repo(repo)
    (repo / '.gitattributes').write_bytes(b'notes.txt -text\n')
    path = repo / 'notes.txt'
    original = 'first\u2028line\r\nkeep\r\n'.encode()
    edited = 'changed\u2028line\r\nkeep\r\n'.encode()
    path.write_bytes(original)
    git(repo, 'add', '.gitattributes', 'notes.txt')
    git(repo, 'commit', '-m', 'Keep original line endings')
    path.write_bytes(edited)
    window._open_git_repository(str(repo))
    view = window.git_diff_view
    for staged, expected in ((False, edited), (True, original)):
        window.git_panel.changes_widget.view_diff.emit(path.name, staged)
        until(lambda: view._hunk_patches and view._ctx_staged == staged)
        view._apply_hunk(0)
        until(lambda: not view._hunk_busy)
        assert subprocess.check_output(['git', 'show', ':notes.txt'], cwd=repo) == expected
        assert path.read_bytes() == edited


def test_long_repository_titles_keep_suffix_and_restore_full_name(window):
    from PyQt6.QtWidgets import QStyleOptionComboBox

    name = 'botanical_collection_' * 3 + 'orchids'
    picker = window._git_picker
    label = window._git_single_repo
    picker.addItems([name, 'ferns'])
    picker.setCurrentIndex(picker.findText(name))
    label.setText(name)
    for width in (160, 1200, 160):
        label.resize(width, 32)
        picker.resize(width, 32)
        option = QStyleOptionComboBox()
        picker.initStyleOption(option)
        for shown in (label.display_text(), option.currentText):
            if width == 160:
                assert shown != name and shown.endswith('orchids')
            else:
                assert shown == name
        assert picker.currentText() == label.text() == name


def test_single_root_title_becomes_a_picker_after_refresh(window, tmp_path):
    parent = tmp_path.resolve() / 'shelf'
    init_repo(parent)
    window.working_dir_combo.setCurrentText(str(parent))
    window._apply_working_dir()
    window._toggle_git_panel()
    picker = window._git_picker
    assert window._git_single_repo.isVisible()
    assert window._git_single_repo.text() == 'shelf'
    assert window._git_single_repo.toolTip() == str(parent)
    assert not picker.isVisible()

    child = parent / 'edition'
    git(parent, 'worktree', 'add', '-b', 'revision', child)
    window.git_panel.header.refresh_btn.click()
    until(lambda: picker.isVisible() and picker.count() == 2)
    assert not window._git_single_repo.isVisible()
    assert picker.currentData() == str(parent)
    choose(picker, child)
    until(lambda: window.git_panel.header.branch_combo.currentText() == 'revision')


def test_repository_choice_survives_restart_and_missing_child(window, app, tmp_path):
    import app_config
    from main_window import MainWindow

    parent = tmp_path.resolve() / 'gallery'
    child = parent / 'prints'
    init_repo(parent)
    init_repo(child)
    git(child, 'checkout', '-b', 'layout')
    window.working_dir_combo.setCurrentText(str(parent))
    window._apply_working_dir()
    window._toggle_git_panel()
    until(lambda: window._git_picker.count() == 2)
    parent_choices = window._git_picker.saved_choices()
    choose(window._git_picker, child)
    window._write_workspace_snapshot()
    entries = app_config.read_config()['workspace_snapshot']['windows']
    entry = next(e for e in entries if e['window_id'] == window._workspace_id)
    # A fresh window uses the folder preference, but restoring the other
    # window for the same directory must keep its original parent selection.
    other = GitRepositoryPicker(defaults=app_config.read_config()['git_repository_defaults'])
    try:
        other.set_workspace(str(parent))
        assert other.currentData() == str(child)
        other.restore_choices(parent_choices)
        assert other.currentData() == str(parent)
    finally:
        other.cancel_scan()
        other.deleteLater()
    choose(window._git_picker, parent)
    for missing in (False, True):
        if missing:
            child.rename(tmp_path / 'moved')
        fresh = MainWindow()
        try:
            fresh.show()
            fresh._apply_restored_window_state(entry)
            picker = fresh._git_picker
            if missing:
                until(lambda: picker.count() == 1)
                assert picker.active_root == ''
                assert fresh.git_panel.git_manager._repo_path is None
                choose(picker, parent)
                assert picker.active_root == str(parent)
            else:
                until(lambda: picker.count() == 2)
                assert picker.active_root == str(child)
                until(lambda: fresh.git_panel.header.branch_combo.currentText() == 'layout')
        finally:
            fresh._force_closing = True
            app.sendEvent(fresh, QCloseEvent())
            fresh.deleteLater()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_scan_arriving_while_popup_is_open_keeps_clicked_repository(app, tmp_path):
    base = tmp_path.resolve()
    first, last, added = (base / name for name in ('east', 'west', 'central'))
    init_repo(first)
    init_repo(last)
    picker = GitRepositoryPicker()
    picker.resize(320, 32)
    picker.show()
    try:
        picker.set_workspace(str(base))
        until(lambda: picker.count() == 2)
        choose(picker, first)
        picker.showPopup()
        view = picker.view()
        row = picker.findData(str(last))
        click = view.visualRect(picker.model().index(row, 0)).center()
        assert view.indexAt(click).data(Qt.ItemDataRole.UserRole) == str(last)
        init_repo(added)
        completed = []
        picker.scan_finished.connect(lambda token, roots: completed.append(token))
        picker.rescan()
        until(lambda: picker._scan in completed)
        assert picker.count() == 2
        assert view.indexAt(click).data(Qt.ItemDataRole.UserRole) == str(last)
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=click)
        until(lambda: picker.count() == 3 and not view.isVisible())
        assert picker.currentData() == picker.active_root == str(last)
    finally:
        picker.cancel_scan()
        picker.close()
        picker.deleteLater()


@pytest.mark.parametrize('refresh', ['toolbar', 'poll'])
def test_moved_child_requires_selection_before_parent_actions(window, tmp_path, refresh):
    parent = tmp_path.resolve() / 'album'
    child = parent / 'maps'
    init_repo(parent)
    init_repo(child)
    window.working_dir_combo.setCurrentText(str(parent))
    window._apply_working_dir()
    window._open_git_repository(str(child))
    picker = window._git_picker
    until(lambda: picker.count() == 2 and not window.git_panel._active_workers)
    window.git_panel.commit_widget.set_message('Maps draft')
    child.rename(tmp_path / 'moved')
    if refresh == 'toolbar':
        window.git_panel.header.refresh_btn.click()
    else:
        window.git_panel.git_manager.status_changed.emit()
    until(lambda: picker.findData(str(child)) == -1)
    assert picker.currentIndex() == -1
    assert picker.isVisible()
    assert window.git_panel.git_manager._repo_path is None
    assert not window.git_panel.commit_widget.isVisible()
    window._toggle_git_panel()
    window._toggle_git_panel()
    assert picker.active_root == ''
    choose(picker, parent)
    assert window.git_panel.git_manager._repo_path == str(parent)
    assert window.git_panel.commit_widget.message_input.toPlainText() == ''
    assert window._git_single_repo.text() == parent.name
    (tmp_path / 'moved').rename(child)
    window.git_panel.header.refresh_btn.click()
    until(lambda: picker.findData(str(child)) >= 0)
    choose(picker, child)
    assert window.git_panel.commit_widget.message_input.toPlainText() == 'Maps draft'


def test_changing_workspaces_restores_explicit_repository_and_draft(window, tmp_path):
    east, west = tmp_path.resolve() / 'east', tmp_path.resolve() / 'west'
    for directory in (east, west):
        init_repo(directory / 'atlas')
        init_repo(directory / 'ledger')
    picker = window._git_picker
    for i, directory in enumerate((east, west, east, west)):
        window.working_dir_combo.setCurrentText(str(directory))
        window._apply_working_dir()
        if not window.git_panel_visible:
            window._toggle_git_panel()
        until(lambda: picker.count() == 2)
        if i < 2:
            assert not picker.active_root
            choose(picker, directory / 'atlas')
        assert picker.active_root == str(directory / 'atlas')
        edit = window.git_panel.commit_widget.message_input
        assert edit.toPlainText() == (directory.name if i >= 2 else '')
        edit.setPlainText(directory.name)


def test_close_window_with_work_in_two_repositories(window, tmp_path):
    base = tmp_path.resolve()
    repos = [base / 'north', base / 'south']
    for root in repos:
        init_repo(root)
    window.working_dir_combo.setCurrentText(str(base))
    window._apply_working_dir()
    window._toggle_git_panel()
    picker = window._git_picker
    until(lambda: picker.count() == 2)
    processes = []
    for root in repos:
        choose(picker, root)
        manager = window.git_panel.git_manager
        started = Event()

        def read_stdin(gm=manager, ready=started):
            # Keep this real, read-only git process waiting for input until close.
            with gm._spawn_git(['hash-object', '--stdin'], stdin=subprocess.PIPE) as proc:
                processes.append(proc)
                ready.set()
                try:
                    return proc.wait(timeout=10)
                finally:
                    gm._release_proc(proc)

        window.git_panel._run_git_async(read_stdin, 'test')
        until(started.is_set)
    assert len(window._pending_git_panels) == 1
    assert all(proc.poll() is None for proc in processes)
    window._force_closing = True
    window.close()
    assert all(proc.poll() is not None for proc in processes)
    assert not window._pending_git_panels
    assert not window.git_panel._active_workers


@pytest.mark.parametrize('setting', [
    'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR', 'GIT_OBJECT_DIRECTORY',
])
def test_git_panel_uses_selected_repository_with_inherited_git_environment(app, tmp_path, monkeypatch, setting):
    first, second = tmp_path.resolve() / 'blue', tmp_path.resolve() / 'green'
    for root in (first, second):
        init_repo(root)
    (second / 'notes.txt').write_text('green revised\n')
    inherited = {
        'GIT_DIR': first / '.git',
        'GIT_WORK_TREE': first,
        'GIT_INDEX_FILE': first / '.git' / 'index',
        'GIT_COMMON_DIR': first / '.git',
        'GIT_OBJECT_DIRECTORY': first / '.git' / 'objects',
    }
    manager = GitManager()
    try:
        with monkeypatch.context() as context:
            context.setenv(setting, str(inherited[setting]))
            assert manager.set_repository(str(second), exact=True)
            assert manager.stage_file('notes.txt')
    finally:
        manager._stop_watching()
    assert git(second, 'diff', '--cached', '--name-only') == 'notes.txt'
    assert git(second, 'show', ':notes.txt') == 'green revised'
    assert git(first, 'status', '--porcelain') == ''


def test_incomplete_git_directory_is_not_a_selectable_worktree(window, tmp_path):
    workspace = tmp_path.resolve()
    real = workspace / 'maps'
    init_repo(real)
    partial = workspace / 'archive'
    metadata = partial / '.git'
    metadata.mkdir(parents=True)
    (metadata / 'HEAD').write_text('ref: refs/heads/main\n')
    window.working_dir_combo.setCurrentText(str(workspace))
    window._apply_working_dir()
    completed = []
    picker = window._git_picker
    picker.scan_finished.connect(lambda *args: completed.append(True))
    window._toggle_git_panel()
    until(lambda: completed)
    assert picker.findData(str(partial)) == -1
    assert picker.active_root == str(real)
    assert window.git_panel.git_manager._repo_path == str(real)


def test_two_windows_stage_and_commit_in_independent_repositories_with_same_name(window, app, tmp_path):
    from main_window import MainWindow
    base = tmp_path.resolve()
    left, right = base / 'left' / 'atlas', base / 'right' / 'atlas'
    for root in (left, right):
        init_repo(root)
        (root / 'notes.txt').write_text(root.parent.name + ' draft\n')
    other = MainWindow()
    try:
        other.show()
        for win, root in ((window, left), (other, right)):
            win.working_dir_combo.setCurrentText(str(base))
            win._apply_working_dir()
            win._open_git_repository(str(root))
            until(lambda: win._git_picker.count() == 2)
            win.git_panel.commit_widget.set_message(root.parent.name)
            assert win._git_picker.currentData() == str(root)
        window.git_panel.changes_widget.stage_all_btn.click()
        until(lambda: git(left, 'diff', '--cached', '--name-only') == 'notes.txt')
        assert git(right, 'diff', '--cached', '--name-only') == ''
        assert other.git_panel.commit_widget.message_input.toPlainText() == 'right'
        other.git_panel.changes_widget.stage_all_btn.click()
        until(lambda: git(right, 'diff', '--cached', '--name-only') == 'notes.txt')
        assert window._git_picker.currentData() == str(left)
        assert window.git_panel.commit_widget.message_input.toPlainText() == 'left'
        window.git_panel.commit_widget.commit_btn.click()
        other.git_panel.commit_widget.commit_btn.click()
        until(lambda: not window.git_panel._commit_running and not other.git_panel._commit_running)
        for root in (left, right):
            assert git(root, 'log', '-1', '--format=%s') == root.parent.name
            assert git(root, 'show', 'HEAD:notes.txt') == root.parent.name + ' draft'
            assert git(root, 'status', '--porcelain') == ''
    finally:
        other._force_closing = True
        app.sendEvent(other, QCloseEvent())
        other.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_single_file_actions_preserve_neighbor_with_matching_name(window, tmp_path):
    repo = tmp_path.resolve() / '图册 archive'
    init_repo(repo)
    target, neighbor = 'report[ab].txt', 'reporta.txt'
    for name in (target, neighbor):
        (repo / name).write_text('original\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-m', 'Add reports')
    for name in (target, neighbor):
        (repo / name).write_text(name + ' revised\n')
    window.working_dir_combo.setCurrentText(str(repo))
    window._apply_working_dir()
    window._open_git_repository(str(repo))
    panel = window.git_panel
    panel.changes_widget.stage_file.emit(target)
    until(lambda: not panel._active_workers)
    assert git(repo, 'diff', '--cached', '--name-only') == target
    assert neighbor + ' revised' not in panel.git_manager.get_diff(target, staged=True)
    git(repo, 'add', '--', neighbor)
    panel.changes_widget.unstage_file.emit(target)
    until(lambda: not panel._active_workers)
    assert git(repo, 'diff', '--cached', '--name-only') == neighbor
    (repo / neighbor).write_text('keep this edit\n')
    assert panel.git_manager.discard_changes(target)
    assert (repo / target).read_text() == 'original\n'
    assert (repo / neighbor).read_text() == 'keep this edit\n'


@pytest.mark.skipif(os.name == 'nt', reason='Angle brackets are unavailable in Windows filenames')
def test_literal_arrow_in_names_and_both_sides_of_rename(app, tmp_path):
    repo = tmp_path.resolve()
    init_repo(repo)
    old, new = 'first -> draft.txt', 'second -> final.txt'
    git(repo, 'mv', 'notes.txt', old)
    git(repo, 'commit', '-m', 'Name draft')
    git(repo, 'mv', old, new)
    regular = 'notes -> 版本.txt'
    (repo / regular).write_text('addition')
    manager = GitManager()
    assert manager.set_repository(str(repo), exact=True)
    try:
        staged, changes = manager.get_status()
        assert [(item.old_path, item.path) for item in staged] == [(old, new)]
        assert [(item.old_path, item.path) for item in changes] == [(None, regular)]
        assert manager.discard_changes(regular)
        assert not (repo / regular).exists()
        assert (repo / new).is_file()
    finally:
        manager._stop_watching()


def test_nested_repository_boundary_with_path_list_separator(app, tmp_path):
    parent = tmp_path.resolve() / ('library' + os.pathsep + 'shelf')
    child = parent / 'book'
    init_repo(parent)
    init_repo(child)
    manager = GitManager()
    assert manager.set_repository(str(child), exact=True)
    manager._stop_watching()
    (child / '.git').rename(tmp_path / 'saved-metadata')
    assert not manager.stage_all()
    assert git(parent, 'diff', '--cached', '--name-only') == ''


def test_real_index_lock_retry_stays_in_original_repo_after_switch(window, tmp_path, monkeypatch):
    import git_manager
    base = tmp_path.resolve()
    left, right = base / 'east', base / 'west'
    target = 'edition[1].txt'
    for root in (left, right):
        init_repo(root)
        (root / target).write_text('selected file')
        (root / 'edition1.txt').write_text('keep untracked')
    window.working_dir_combo.setCurrentText(str(base))
    window._apply_working_dir()
    window._open_git_repository(str(left))
    picker = window._git_picker
    until(lambda: picker.count() == 2 and not window.git_panel._active_workers)
    observed_lock = Event()
    is_lock = git_manager._is_lock_contention

    def observe(message):
        locked = is_lock(message)
        if locked:
            observed_lock.set()
        return locked

    monkeypatch.setattr(git_manager, '_is_lock_contention', observe)
    lock = left / '.git' / 'index.lock'
    lock.touch(exist_ok=False)
    try:
        window.git_panel.changes_widget.stage_file.emit(target)
        until(observed_lock.is_set)
        choose(picker, right)
    finally:
        lock.unlink()
    until(lambda: not window._pending_git_panels)
    assert git(left, 'diff', '--cached', '--name-only') == target
    assert git(right, 'diff', '--cached', '--name-only') == ''


@pytest.mark.skipif(os.name == 'nt', reason='Creating symlinks can require Windows developer mode')
def test_discard_untracked_symlink_leaves_other_repository_intact(app, tmp_path):
    left, right = tmp_path.resolve() / 'left', tmp_path.resolve() / 'right'
    for root in (left, right):
        init_repo(root)
    link = left / 'reference'
    link.symlink_to(right / 'notes.txt')
    manager = GitManager()
    assert manager.set_repository(str(left), exact=True)
    try:
        assert manager.discard_changes(link.name)
        assert not link.is_symlink()
        assert (right / 'notes.txt').read_text() == 'right\n'
        assert git(right, 'status', '--porcelain') == ''
    finally:
        manager._stop_watching()


@pytest.mark.skipif(os.name == 'nt', reason='CR and LF are unavailable in Windows filenames')
def test_status_keeps_exact_control_characters_in_filenames(app, tmp_path):
    root = tmp_path.resolve()
    init_repo(root)
    names = {'draft\r1.txt', 'draft\r\n2.txt', 'sec\u2028tion.txt', ':(glob)draft.txt'}
    for name in names:
        (root / name).write_text('example')
    manager = GitManager()
    assert manager.set_repository(str(root), exact=True)
    try:
        assert {f.path for f in manager.get_status()[1]} == names
        for name in names:
            assert manager.stage_file(name)
        assert {f.path for f in manager.get_status()[0]} == names
    finally:
        manager._stop_watching()


def test_discard_recreated_untracked_file_preserves_staged_deletion(app, tmp_path):
    root = tmp_path.resolve()
    init_repo(root)
    git(root, 'rm', 'notes.txt')
    (root / 'notes.txt').write_text('local replacement')
    manager = GitManager()
    assert manager.set_repository(str(root), exact=True)
    try:
        assert manager.discard_changes('notes.txt')
        assert not (root / 'notes.txt').exists()
        assert git(root, 'diff', '--cached', '--name-status') == 'D\tnotes.txt'
    finally:
        manager._stop_watching()


def test_conflict_list_preserves_unicode_line_separator_in_filename(app, tmp_path):
    root = tmp_path.resolve()
    init_repo(root)
    name = 'chapter\u2028notes.txt'
    path = root / name
    path.write_text('initial\n')
    git(root, 'add', '--', name)
    git(root, 'commit', '-m', 'Start chapter')
    git(root, 'checkout', '-b', 'review')
    path.write_text('review\n')
    git(root, 'commit', '-am', 'Review chapter')
    git(root, 'checkout', 'main')
    path.write_text('main\n')
    git(root, 'commit', '-am', 'Edit chapter')
    with pytest.raises(subprocess.CalledProcessError) as failure:
        git(root, 'merge', 'review')
    assert failure.value.returncode == 1
    manager = GitManager()
    assert manager.set_repository(str(root), exact=True)
    try:
        assert manager.get_conflict_files() == [name]
        assert manager.resolve_conflict_with(name, 'ours')
        assert not manager.get_conflict_files()
        assert path.read_text() == 'main\n'
    finally:
        manager._stop_watching()
