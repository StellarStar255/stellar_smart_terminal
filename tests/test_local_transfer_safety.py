import os
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication

import explorer_widget as ew
from ssh_process_io import TransferCancellation, TransferCancelledError


@pytest.fixture(scope="session")
def transfer_app():
    # Keep one Qt application alive across transfers and editor dialogs.
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(tmp_path, transfer_app):
    app = transfer_app
    widget = ew.ExplorerPanel()
    widget.set_root_path(str(tmp_path))
    with patch.object(widget, '_resolve_paste_conflict', return_value=('overwrite', False)), \
            patch.object(ew.QMessageBox, 'warning') as warning:
        yield widget, warning
    widget.deleteLater()
    app.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
    app.processEvents()


@pytest.mark.parametrize('drop', [True, False])
@pytest.mark.parametrize('failure', ['missing', 'full'])
def test_failed_overwrite(panel, tmp_path, drop, failure):
    widget, warning = panel
    target = tmp_path / 'collection'
    target.mkdir()
    source = tmp_path / 'leaf.txt'
    dst = target / source.name
    dst.write_text('original')
    if failure == 'full':
        source.write_text('incoming')

    def fail(_src, path, report):
        Path(path).write_text('partial')
        raise OSError(28, 'disk full')

    with patch.object(ew, '_copy_file_reporting', fail):
        if drop:
            widget._handle_drop_copy([str(source)], str(target))
        else:
            widget._clipboard_paste_into(str(target), items=[('local', str(source))])
    assert warning.called
    assert dst.read_text() == 'original'
    assert list(target.iterdir()) == [dst]


@pytest.mark.parametrize('restore', [True, False])
@pytest.mark.parametrize('move', [True, False])
def test_directory_commit_failure(tmp_path, restore, move):
    src, dst = tmp_path / 'cedar', tmp_path / 'maple'
    src.mkdir()
    dst.mkdir()
    (src / 'new').write_text('new')
    (dst / 'old').write_text('old')
    rename = ew.rename_new_entry

    def fail(path, target):
        if restore and Path(path).name == 'previous':
            return rename(path, target)
        raise OSError('busy')

    with patch.object(ew, 'rename_new_entry', fail), pytest.raises(OSError if restore else RuntimeError) as err:
        ew.copy_local_entry(src, dst, move, expected=ew._entry_version(dst))
    assert (src / 'new').read_text() == 'new'
    backup = dst if restore else next(tmp_path.glob('.stellar-copy-*/previous'))
    assert (backup / 'old').read_text() == 'old'
    if not restore:
        assert str(backup) in str(err.value)


@pytest.mark.parametrize('event', ['cancel', 'replace', 'create'])
def test_late_changes(tmp_path, event):
    src, dst = tmp_path / 'bud', tmp_path / 'bloom'
    src.write_text('fresh')
    expected = None
    if event != 'create':
        dst.write_text('original')
        expected = ew._entry_version(dst)
    request = TransferCancellation()

    def progress(_):
        if event == 'cancel':
            request.cancel()
        else:
            dst.write_text('other writer')

    with pytest.raises(TransferCancelledError if event == 'cancel' else FileExistsError):
        request.wrap(ew.copy_local_entry)(src, dst, False, progress, expected)
    assert dst.read_text() == ('original' if event == 'cancel' else 'other writer')
    assert not list(tmp_path.glob('.stellar-copy-*'))


@pytest.mark.parametrize('drop', [True, False])
@pytest.mark.parametrize('decision', ['empty', 'keep', 'overwrite'])
def test_batch_names(panel, tmp_path, decision, drop):
    widget, warning = panel
    widget._resolve_paste_conflict.return_value = (decision, True)
    target = tmp_path / 'basket'
    target.mkdir()
    sources = []
    contents = ['almond', 'fig', 'hazelnut']
    for i, content in enumerate(contents):
        path = tmp_path / str(i) / '种子.txt'
        path.parent.mkdir()
        path.write_text(content)
        sources.append(str(path))
    if decision != 'empty':
        (target / '种子.txt').write_text('old')
    if drop:
        widget._handle_drop_copy(sources, str(target))
    else:
        widget._clipboard_paste_into(str(target), items=[('local', path) for path in sources])
    assert not warning.called
    if decision == 'keep':
        contents.insert(0, 'old')
    assert sorted(p.read_text() for p in target.iterdir()) == sorted(contents)


@pytest.mark.parametrize('move', [True, False])
@pytest.mark.parametrize('case', ['ancestor', 'recursive', 'alias', 'dangling'])
def test_path_relationships(panel, tmp_path, move, case):
    widget, warning = panel
    folder = tmp_path / 'grove'
    folder.mkdir()
    src = folder / 'grove'
    src.write_text('safe')
    target = tmp_path
    if case == 'recursive':
        src = folder
        target = folder / 'child'
        target.mkdir()
    elif case in ('alias', 'dangling'):
        target = tmp_path / 'alias'
        try:
            if case == 'alias':
                target.symlink_to(folder, target_is_directory=True)
            else:
                target.mkdir()
                (target / src.name).symlink_to(tmp_path / 'absent')
        except OSError:
            pytest.skip('symlinks unavailable')
    with patch.object(ew.QMessageBox, "question", return_value=ew.QMessageBox.StandardButton.Yes):
        widget._clipboard_paste_into(str(target), items=[('local', str(src))], move_mode=move)
    if case == 'dangling':
        assert not (tmp_path / 'absent').exists()
        assert (target / src.name).read_text() == 'safe'
        assert not (target / src.name).is_symlink()
        assert src.exists() != move
        return
    assert (folder / 'grove').read_text() == 'safe'
    if case == 'alias':
        assert (folder / 'grove (1)').exists() != move
    else:
        assert warning.called
    assert not list(tmp_path.rglob('.stellar-copy-*'))


@pytest.mark.parametrize('replacement', ['same', 'text', 'clear', 'none', 'during'])
def test_cut_ownership(panel, tmp_path, replacement):
    from PyQt6.QtCore import QMimeData, QUrl
    import explorer_clipboard as clipboard

    widget, warning = panel
    src, target = tmp_path / 'seed.txt', tmp_path / 'storage'
    src.write_text('seed')
    system = QApplication.clipboard()
    clipboard.set_items([('local', str(src))], push_local_paths=[str(src)], cut=True)
    try:
        assert clipboard.is_cut()
        if replacement == 'same':
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(src))])
            system.setMimeData(mime)
        elif replacement == 'text':
            system.setText('a different selection')
        elif replacement == 'clear':
            system.clear()
        elif replacement == 'during':
            other = str(tmp_path / 'branch')
            wait = widget._wait_future_with_progress

            def recopy(*args, **kwargs):
                clipboard.set_items([('local', other)], push_local_paths=[other], cut=True)
                wait(*args, **kwargs)

            widget._wait_future_with_progress = recopy
        widget._clipboard_paste_into(str(target))
        assert not warning.called
        assert src.exists() == (replacement not in ('none', 'during'))
        assert (target / src.name).exists() == (replacement not in ('text', 'clear'))
        assert clipboard.is_cut() == (replacement == 'during')
        if replacement == 'during':
            assert clipboard.effective_items() == [('local', other)]
    finally:
        system.clear()
        clipboard.clear()


@pytest.mark.parametrize('directory', [True, False])
@pytest.mark.parametrize('overwrite', [True, False])
def test_same_volume_move_without_progress(tmp_path, directory, overwrite):
    src, dst = tmp_path / 'sprout', tmp_path / 'tree'
    if directory:
        src.mkdir()
    (src / 'fruit' if directory else src).write_text('new')
    expected = None
    if overwrite:
        dst.write_text('old')
        expected = ew._entry_version(dst)
    ew.copy_local_entry(src, dst, True, expected=expected)
    assert not src.exists()
    assert (dst / 'fruit' if directory else dst).read_text() == 'new'
    assert not list(tmp_path.glob('.stellar-copy-*'))


def test_external_drop_preserves_every_file(panel, tmp_path):
    from PyQt6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PyQt6.QtGui import QDropEvent

    widget, warning = panel
    target = tmp_path / 'shelf'
    target.mkdir()
    widget.set_root_path(str(target))
    sources = []
    for i in range(12):
        path = tmp_path / str(i) / 'sample.dat'
        path.parent.mkdir()
        path.write_bytes(bytes([i]) * (10000 + i))
        sources.append(path)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in sources])
    event = QDropEvent(QPointF(-1, -1), Qt.DropAction.CopyAction, mime,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    widget.tree_view.dropEvent(event)
    assert event.isAccepted()
    assert not warning.called
    assert sorted(p.read_bytes() for p in target.iterdir()) == [p.read_bytes() for p in sources]


def test_concurrent_publication_is_exclusive(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    gate = Barrier(2, timeout=5)
    dst = tmp_path / 'shared'
    sources = [tmp_path / name for name in ('first', 'second')]
    for source in sources:
        source.write_text(source.name)

    def publish(src):
        try:
            ew.copy_local_entry(src, dst, on_bytes=lambda _: gate.wait())
            return src.name
        except FileExistsError:
            return None

    with ThreadPoolExecutor(2) as pool:
        winners = [name for name in pool.map(publish, sources) if name]
    assert winners == [dst.read_text()]
    assert not list(tmp_path.glob('.stellar-copy-*'))


def test_batch_does_not_replace_another_selected_source(panel, tmp_path):
    widget, warning = panel
    target = tmp_path / 'basket'
    target.mkdir()
    local = target / 'seed'
    outside = tmp_path / 'seed'
    local.write_text('local')
    outside.write_text('outside')
    widget._handle_drop_copy([str(outside), str(local)], str(target))
    assert not warning.called
    assert local.read_text() == 'local'
    assert (target / 'seed (1)').read_text() == 'outside'


def test_force_stop_during_overwrite(panel, tmp_path):
    from threading import Event
    from PyQt6.QtCore import QTimer

    widget, warning = panel
    src, other, target = tmp_path / 'first', tmp_path / 'second', tmp_path / 'out'
    target.mkdir()
    src.write_text('incoming')
    other.write_text('queued')
    dst = target / src.name
    dst.write_text('old')
    started, resume = Event(), Event()
    copy = ew._copy_file_reporting

    def pause(*args):
        copy(*args)
        started.set()
        assert resume.wait(5)

    timer = QTimer(widget)

    def stop():
        if started.is_set():
            timer.stop()
            job = widget._active_transfer_job()
            job._request_cancel()
            job._request_force_cancel()
            resume.set()

    timer.timeout.connect(stop)
    timer.start(10)
    with patch.object(ew, '_copy_file_reporting', pause):
        widget._clipboard_paste_into(str(target), items=[('local', str(p)) for p in (src, other)])
    assert resume.is_set()
    assert not warning.called
    assert dst.read_text() == 'old'
    assert list(target.iterdir()) == [dst]


def test_move_here_shortcut_and_undo(panel, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    import explorer_clipboard as clipboard

    widget, warning = panel
    tree = widget.tree_view
    source = tmp_path / "river.txt"
    source.write_text("map")
    target = tmp_path / "atlas"
    target.mkdir()
    widget.show()
    widget.activateWindow()
    tree.setFocus()
    assert QTest.qWaitForWindowActive(widget)
    ctrl = Qt.KeyboardModifier.ControlModifier
    move = ctrl | Qt.KeyboardModifier.AltModifier

    def select(path):
        for _ in range(100):
            index = widget._proxy.mapFromSource(widget.model.index(str(path)))
            if index.isValid() and tree.visualRect(index).isValid():
                QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=tree.visualRect(index).center())
                assert Path(widget._proxy.filePath(tree.currentIndex())) == path
                return
            QTest.qWait(10)
        pytest.fail("Tree did not load selection")

    try:
        select(source)
        QTest.keyClick(tree, Qt.Key.Key_C, ctrl)
        assert [(kind, Path(item)) for kind, item in clipboard.effective_items()] == [('local', source)]
        select(target)
        widget.search_edit.setFocus()
        QTest.keyClick(widget.search_edit, Qt.Key.Key_V, move)
        assert source.exists() and not (target / source.name).exists()
        widget.search_edit.clear()
        QTest.qWait(50)
        tree.setFocus()
        select(target)
        assert tree.hasFocus() and Path(widget._selected_target_directory()) == target
        QTest.keyClick(tree, Qt.Key.Key_V, move)
        assert not source.exists() and (target / source.name).read_text() == 'map'
        assert not clipboard.has_pastable()
        QTest.qWait(100)
        assert list(map(Path, widget._selection_paths_including(None))) == [target / source.name]
        assert tree.visualRect(tree.currentIndex()).isValid()
        QTest.keyClick(tree, Qt.Key.Key_Z, ctrl)
        assert source.read_text() == 'map' and not (target / source.name).exists()
        QTest.keyClick(tree, Qt.Key.Key_Z, ctrl | Qt.KeyboardModifier.ShiftModifier)
        assert not source.exists() and (target / source.name).read_text() == 'map'
        assert not warning.called
    finally:
        QApplication.clipboard().clear()
        clipboard.clear()


def test_move_here_external_urls_and_menu(panel, tmp_path):
    from PyQt6.QtCore import QMimeData, QPoint, QUrl
    import explorer_clipboard as clipboard
    from i18n import t

    widget, warning = panel
    system = QApplication.clipboard()
    source = tmp_path / "maps"
    source.mkdir()
    paths = [source / "oak.txt", source / "forest"]
    paths[0].write_text("seed")
    paths[1].mkdir()
    (paths[1] / "pine.txt").write_text("cone")
    try:
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        system.setMimeData(mime)
        widget._move_here(str(source))
        assert all(p.exists() for p in paths) and clipboard.has_pastable()
        menu = widget._build_context_menu(QPoint(-1, -1))
        action = next(a for a in menu.actions() if a.text().split('\t')[0] == t("explorer.move_here"))
        action.trigger()
        assert not any(p.exists() for p in paths)
        assert (tmp_path / 'oak.txt').read_text() == 'seed'
        assert (tmp_path / 'forest' / 'pine.txt').read_text() == 'cone'
        assert not clipboard.has_pastable() and not warning.called
        clipboard.set_items([('remote', 'catalog', '/leaf', None)])
        widget._move_here(str(tmp_path / 'ignored'))
        assert not (tmp_path / 'ignored').exists()
    finally:
        system.clear()
        clipboard.clear()


def test_move_here_does_not_consume_stale_menu_or_cancelled_copy(panel, tmp_path):
    import explorer_clipboard as clipboard
    from PyQt6.QtWidgets import QMenu
    from i18n import t

    widget, warning = panel
    target = tmp_path / 'archive'
    target.mkdir()
    first, second = tmp_path / 'novel', tmp_path / 'poem'
    first.write_text('first')
    second.write_text('second')

    def copy(path):
        clipboard.set_items([('local', str(path))], push_local_paths=[str(path)])

    try:
        copy(first)
        menu = QMenu(widget)
        widget._add_paste_actions(menu, str(target))
        action = next(a for a in menu.actions() if a.text().split('\t')[0] == t("explorer.move_here"))
        copy(second)
        action.trigger()
        assert first.exists() and second.exists() and not list(target.iterdir())
        (target / second.name).write_text('existing')
        widget._resolve_paste_conflict.return_value = None
        widget._move_here(str(target))
        assert second.exists() and (target / second.name).read_text() == 'existing'
        assert not clipboard.is_cut() and clipboard.has_pastable()
        (target / second.name).unlink()
        widget._clipboard_paste_into(str(target))
        assert second.exists() and (target / second.name).read_text() == 'second'
        assert not warning.called
    finally:
        QApplication.clipboard().clear()
        clipboard.clear()


@pytest.fixture
def files_clipboard(panel):
    import explorer_clipboard as clipboard
    try:
        yield clipboard
    finally:
        QApplication.clipboard().clear()
        clipboard.clear()


@pytest.mark.parametrize("child_first", [False, True])
def test_move_nested_selection(panel, files_clipboard, tmp_path, child_first):
    widget, warning = panel
    parent = tmp_path / '树林🌲'
    parent.mkdir()
    child = parent / '杉.txt'
    child.write_text('tree')
    paths = list(map(str, [parent, child]))
    if child_first:
        paths.reverse()
    files_clipboard.set_items([('local', p) for p in paths], paths, cut=True)
    assert files_clipboard.is_cut_path(str(parent))
    target = tmp_path / 'garden'
    widget._clipboard_paste_into(str(target))
    assert (target / parent.name / child.name).read_text() == 'tree'
    assert not (target / child.name).exists()
    assert not warning.called and not files_clipboard.effective_items()
    assert not files_clipboard.is_cut_path(str(parent))
    widget._undo_drop_move()
    assert child.read_text() == 'tree'


@pytest.mark.parametrize('cut', [True, False])
def test_move_rejects_replacement(panel, files_clipboard, tmp_path, cut):
    widget, warning = panel
    src = tmp_path / 'old'
    src.write_text('original')
    files_clipboard.set_items([('local', str(src))], [str(src)], cut=cut)
    src.rename(tmp_path / 'saved')
    src.write_text('replaced')
    target = tmp_path / 'out'
    widget._clipboard_paste_into(str(target), move_mode=None if cut else True)
    assert warning.called and not list(target.iterdir())
    assert src.read_text() == 'replaced' and not widget._move_history


def test_retry_only_failed_cut(panel, files_clipboard, tmp_path):
    widget, warning = panel
    paths = [tmp_path / 'sun', tmp_path / 'rain']
    for path in paths:
        path.write_text(path.name)
    items = [('local', str(p)) for p in paths]
    files_clipboard.set_items(items, list(map(str, paths)), cut=True)
    target = tmp_path / 'out'
    original = ew.copy_local_entry

    def fail_one(src, *args):
        if src == str(paths[1]):
            raise OSError('full')
        return original(src, *args)

    with patch.object(ew, 'copy_local_entry', fail_one):
        widget._clipboard_paste_into(str(target))
    assert files_clipboard.is_cut() and files_clipboard.effective_items() == items[1:]
    job, = widget.findChildren(ew.explorer_common.TransferProgressDialog)
    assert set(job.failures()) == {1}
    paths[0].write_text('new')
    job._retry()
    assert not files_clipboard.effective_items() and not warning.called
    assert paths[0].read_text() == 'new'
    assert sorted(p.read_text() for p in target.iterdir()) == ['rain', 'sun']


@pytest.mark.parametrize('redo', [True, False])
def test_move_history_refuses_edit(panel, tmp_path, redo):
    widget, warning = panel
    src, target = tmp_path / 'wind', tmp_path / 'out'
    target.mkdir()
    src.write_text('old')
    widget._handle_drop_move([str(src)], str(target))
    if redo:
        widget._undo_drop_move()
    path = src if redo else target / src.name
    path.write_text('edited')
    (widget._redo_drop_move if redo else widget._undo_drop_move)()
    assert warning.called and path.read_text() == 'edited'


def test_decline_overwrite_move(panel, tmp_path):
    widget, _ = panel
    src, target = tmp_path / 'wind', tmp_path / 'out'
    target.mkdir()
    src.write_text('incoming')
    dst = target / src.name
    dst.write_text('original')
    with patch.object(ew.QMessageBox, 'question', return_value=ew.QMessageBox.StandardButton.No) as ask:
        widget._clipboard_paste_into(str(target), items=[('local', str(src))], move_mode=True)
    assert ask.called and not widget._move_history
    assert src.read_text() == 'incoming' and dst.read_text() == 'original'


@pytest.mark.parametrize('cancel', [True, False])
def test_cross_volume_move_failure(tmp_path, cancel):
    src, target = tmp_path / 'seed', tmp_path / 'garden'
    target.mkdir()
    dst = target / src.name
    src.write_text('incoming')
    dst.write_text('original')
    version = ew._entry_version
    request = TransferCancellation()

    def other_device(path):
        value = version(path)
        return (-1, *value[1:]) if str(path) == str(src) else value

    def fail(_):
        if cancel:
            request.cancel()
        else:
            raise OSError('disk full')

    with patch.object(ew, '_entry_version', other_device), pytest.raises(
            TransferCancelledError if cancel else OSError):
        request.wrap(ew.copy_local_entry)(src, dst, True, fail, version(dst))
    assert src.read_text() == 'incoming' and dst.read_text() == 'original'
    assert not list(target.glob('.stellar-copy-*'))


def test_tree_duplicate_paths_preview(panel, tmp_path, files_clipboard):
    from PyQt6.QtCore import Qt, QItemSelectionModel
    from PyQt6.QtTest import QTest
    widget, warning = panel
    tree = widget.tree_view
    paths = [tmp_path / 'leaf.txt', tmp_path / '木🌿.txt']
    for path in paths:
        path.write_text(path.stem, encoding='utf-8')
    widget.show()
    widget.activateWindow()
    tree.setFocus()
    assert QTest.qWaitForWindowActive(widget)
    QTest.qWait(100)
    previews = []
    widget.file_preview_requested.connect(lambda path, line: previews.append(path))
    tree.setCurrentIndex(widget._proxy.mapFromSource(widget.model.index(str(paths[0]))))
    QTest.keyClick(tree, Qt.Key.Key_Space)
    assert list(map(Path, previews)) == [paths[0]]
    flags = QItemSelectionModel.SelectionFlag
    tree.selectionModel().select(widget._proxy.mapFromSource(widget.model.index(str(paths[1]))),
                                 flags.Select | flags.Rows)
    ctrl = Qt.KeyboardModifier.ControlModifier
    QTest.keyClick(tree, Qt.Key.Key_C, ctrl)
    assert {Path(url.toLocalFile()) for url in QApplication.clipboard().mimeData().urls()} == set(paths)
    QTest.keyClick(tree, Qt.Key.Key_C, ctrl | Qt.KeyboardModifier.AltModifier)
    text = QApplication.clipboard().text()
    assert set(map(Path, text.splitlines())) == set(paths)
    QTest.keyClick(tree, Qt.Key.Key_D, ctrl)
    assert QApplication.clipboard().text() == text and not warning.called
    assert all((tmp_path / (p.stem + ' (1).txt')).read_text(encoding='utf-8') == p.stem for p in paths)


def test_batch_duplicate_max_names_and_links(panel, tmp_path):
    widget, warning = panel
    source = tmp_path / ('林' * 83 + 'ab.txt')
    source.write_text('old')
    link = tmp_path / 'alias'
    try:
        link.symlink_to(source.name)
    except OSError:
        pytest.skip('symlinks unavailable')
    items = [('local', str(path)) for path in (source, link)]
    widget._clipboard_paste_into(str(tmp_path), items=items, duplicate=True)
    assert not warning.called
    copies = [p for p in tmp_path.iterdir() if p.name.endswith(' (1).txt')]
    assert len(copies) == 1 and copies[0].read_text() == 'old'
    assert len(copies[0].name.encode()) <= 255
    assert (tmp_path / 'alias (1)').is_symlink()


def test_move_redo_conflict_and_new_branch(panel, tmp_path):
    widget, warning = panel
    src, target = tmp_path / 'seed', tmp_path / 'out'
    target.mkdir()
    src.write_text('seed')
    widget._handle_drop_move([str(src)], str(target))
    widget._undo_drop_move()
    dst = target / src.name
    dst.write_text('occupied')
    widget._redo_drop_move()
    assert warning.called and dst.read_text() == 'occupied'
    assert src.read_text() == 'seed' and widget._redo_history
    new = tmp_path / 'sprout'
    new.write_text('new')
    widget._handle_drop_move([str(new)], str(target))
    assert not widget._redo_history


@pytest.mark.parametrize('method', ['drag', 'paste', 'redo'])
def test_move_rejects_redirected_parent(panel, tmp_path, method):
    widget, warning = panel
    origin, target, other = [tmp_path / s for s in ('start', 'end', 'other')]
    for folder in (origin, target, other):
        folder.mkdir()
    src = origin / 'parcel.txt'
    src.write_text('original')
    if method == 'drag':
        widget._handle_drop_move([str(src)], str(target))
    else:
        widget._clipboard_paste_into(str(target), items=[('local', str(src))], move_mode=True)
    if method == 'redo':
        widget._undo_drop_move()
    parent = target if method == 'redo' else origin
    saved = tmp_path / 'saved'
    parent.rename(saved)
    try:
        parent.symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip('symlinks unavailable')
    replay = widget._redo_drop_move if method == 'redo' else widget._undo_drop_move
    replay()
    assert warning.called and not list(other.iterdir())
    parent.unlink()
    saved.rename(parent)
    replay()
    assert (parent / src.name).read_text() == 'original'


@pytest.mark.parametrize('change', ['source', 'target', 'missing'])
def test_retry_copy_rejects_changed_path(panel, tmp_path, change):
    widget, warning = panel
    target = tmp_path / 'out'
    sources = [tmp_path / name for name in ('rain', 'wind')]
    for src in sources:
        src.write_text(src.name)
    original = ew.copy_local_entry

    def fail_one(path, *args):
        if path == str(sources[1]):
            raise OSError('full')
        return original(path, *args)

    with patch.object(ew, 'copy_local_entry', fail_one):
        widget._handle_drop_copy(list(map(str, sources)), str(target))
    job, = widget.findChildren(ew.explorer_common.TransferProgressDialog)
    assert set(job.failures()) == {1}
    if change == 'source':
        sources[1].rename(tmp_path / 'saved')
        sources[1].write_text('replacement')
    else:
        target.rename(tmp_path / 'old')
        if change == 'target':
            target.mkdir()
    job._retry()
    assert not (target / sources[1].name).exists()
    if change == 'missing':
        assert not target.exists()
    if change == 'source':
        assert any(j.failures() for j in widget.findChildren(
            ew.explorer_common.TransferProgressDialog) if j is not job)
    else:
        assert warning.called


@pytest.mark.parametrize('event', ['resume', 'cancel', 'close', 'navigate', 'disconnect'])
def test_local_batch_pause_and_lifecycle(panel, tmp_path, event):
    from threading import Event
    from PyQt6.QtCore import QTimer
    widget, warning = panel
    target = tmp_path / 'end'
    alternate = tmp_path / 'other'
    alternate.mkdir()
    paths = [tmp_path / s for s in ('kite', 'wind')]
    for p in paths:
        p.write_text(p.name)
    started, proceed = Event(), Event()
    copy = ew._copy_file_reporting
    observations = []
    timer = QTimer(widget)

    def gate(*args):
        copy(*args)
        if not started.is_set():
            started.set()
            if not proceed.wait(4):
                raise OSError('gate timed out')

    def check():
        if not started.is_set():
            return
        job = widget._active_transfer_job()
        if not observations:
            job._pause_button.click()
            observations.append(job._paused)
            proceed.set()
            timer.setInterval(60)
            return
        timer.stop()
        observations.append(not (target / paths[0].name).exists())
        if event == 'cancel':
            job._request_cancel()
        elif event == 'close':
            widget.close()
        else:
            if event == 'navigate':
                widget.set_root_path(str(alternate))
            if event == 'disconnect':
                target.rename(tmp_path / 'detached')
                target.mkdir()
            job._pause_button.click()

    timer.timeout.connect(check)
    timer.start(5)
    with patch.object(ew, '_copy_file_reporting', gate):
        widget._handle_drop_copy(list(map(str, paths)), str(target))
    assert observations == [True, True]
    assert all(p.read_text() == p.name for p in paths)
    if event in ('cancel', 'close', 'disconnect'):
        assert not list(target.iterdir())
    else:
        assert sorted(p.name for p in target.iterdir()) == ['kite', 'wind']
    if event == 'navigate':
        assert widget._current_path == str(alternate)
    assert not warning.called


def test_insufficient_space_before_copy(panel, tmp_path):
    from types import SimpleNamespace
    widget, warning = panel
    paths = [tmp_path / s for s in ('a', 'b')]
    for p in paths:
        p.write_text('data')
    target = tmp_path / 'out'
    with patch.object(ew.shutil, 'disk_usage', return_value=SimpleNamespace(free=7)):
        widget._handle_drop_copy(list(map(str, paths)), str(target))
    assert warning.called and not list(target.iterdir())


def test_shortcuts_file_info_hidden_enter_and_cancel(panel, files_clipboard, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    widget, warning = panel
    tree = widget.tree_view
    folder = tmp_path / 'folder'
    folder.mkdir()
    path = tmp_path / 'stone.txt'
    path.write_text('rock')
    widget.show()
    widget.activateWindow()
    tree.setFocus()
    assert QTest.qWaitForWindowActive(widget)
    QTest.qWait(80)
    ctrl = Qt.KeyboardModifier.ControlModifier
    tree.setCurrentIndex(widget._proxy.mapFromSource(widget.model.index(str(path))))
    with patch.object(ew.QMessageBox, 'information') as info:
        QTest.keyClick(tree, Qt.Key.Key_I, ctrl)
        assert '4 B' in info.call_args.args[2]
    QTest.keyClick(tree, Qt.Key.Key_X, ctrl)
    assert files_clipboard.is_cut()
    QTest.keyClick(tree, Qt.Key.Key_Escape)
    assert not files_clipboard.is_cut() and path.exists()
    edits = []
    widget.file_edit_requested.connect(lambda p, line: edits.append(p))
    QTest.keyClick(tree, Qt.Key.Key_Down, ctrl)
    assert list(map(Path, edits)) == [path]
    before = widget.is_showing_hidden()
    with patch.object(widget, '_save_show_hidden'):
        QTest.keyClick(tree, Qt.Key.Key_Period, ctrl | Qt.KeyboardModifier.ShiftModifier)
        assert widget.is_showing_hidden() != before
    tree.setCurrentIndex(widget._proxy.mapFromSource(widget.model.index(str(folder))))
    QTest.keyClick(tree, Qt.Key.Key_Down, ctrl)
    assert Path(widget._current_path) == folder and not warning.called


def test_trash_failure_never_deletes(panel, tmp_path):
    widget, _ = panel
    folder = tmp_path / 'forest'
    folder.mkdir()
    path = folder / 'tree'
    path.write_text('tree')
    with patch.object(widget, '_macos_trash_via_finder', return_value=False), \
            patch.object(ew.QFile, 'moveToTrash', return_value=False):
        assert widget._send_to_trash_batch([str(folder)])
        assert widget._send_to_trash_batch([str(path)])
    assert path.read_text() == 'tree'


def test_trash_shortcut_confirms_and_checks_replacement(panel, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    widget, warning = panel
    path = tmp_path / 'journal.txt'
    path.write_text('before')
    widget.show()
    widget.activateWindow()
    tree = widget.tree_view
    tree.setFocus()
    assert QTest.qWaitForWindowActive(widget)
    QTest.qWait(60)
    tree.setCurrentIndex(widget._proxy.mapFromSource(widget.model.index(str(path))))

    def replace(*args, **kwargs):
        path.rename(tmp_path / 'saved')
        path.write_text('replacement')
        return ew.QMessageBox.StandardButton.Yes

    with patch.object(ew.QMessageBox, 'question', replace), patch.object(widget, '_send_to_trash_batch') as trash:
        QTest.keyClick(tree, Qt.Key.Key_Backspace, Qt.KeyboardModifier.ControlModifier)
    assert warning.called and not trash.called and path.read_text() == 'replacement'


def test_transfer_summary_distinguishes_cancel_and_skip(panel):
    from i18n import t
    widget, _ = panel
    job = widget._begin_transfer_job(['a', 'b', 'c', 'd'], 'Batch', retry_failed=lambda rows: False)
    job.enable_local_pause(TransferCancellation())
    job.finish_row(0)
    job.skip_row(1)
    job.finish_row(2, 'disk full')
    widget._end_transfer_job(job)
    assert job.result_summary() == t('transfer.result', done=1, skipped=1, failed=1, canceled=1)
    assert job.result_summary() in job.windowTitle()


@pytest.mark.parametrize('hook', ['_prepare', '_fit_content'])
def test_dialog_style_failure_keeps_prompt(panel, hook):
    widget, _ = panel
    box = ew.QMessageBox(widget)
    box.setText('Keep the original?')
    box.setStandardButtons(box.StandardButton.Yes | box.StandardButton.No)
    box.setDefaultButton(box.StandardButton.No)
    with patch.object(box, hook, side_effect=RuntimeError('style unavailable')):
        box.show()
        assert box.isVisible() and 'Keep the original?' in (box.text() + box.informativeText())
        assert box.defaultButton() == box.button(box.StandardButton.No)
        box.reject()


def test_copy_rejects_replaced_clipboard_path(panel, files_clipboard, tmp_path):
    widget, warning = panel
    src = tmp_path / 'reef.txt'
    src.write_text('original')
    files_clipboard.set_items([('local', str(src))], [str(src)])
    src.rename(tmp_path / 'old')
    src.write_text('replacement')
    widget._clipboard_paste_into(str(tmp_path / 'out'))
    assert warning.called and not (tmp_path / 'out' / src.name).exists()


@pytest.mark.parametrize('success', [True, False])
def test_finder_replacement_never_retrashed(panel, tmp_path, success):
    widget, _ = panel
    path = tmp_path / 'reef.txt'
    path.write_text('before')

    def replace(paths):
        path.rename(tmp_path / 'saved')
        path.write_text('after')
        return success

    with patch.object(ew.sys, 'platform', 'darwin'), patch.object(
            widget, '_macos_trash_via_finder', replace), patch.object(widget, '_send_to_trash') as fallback:
        assert widget._send_to_trash_batch([str(path)])
        assert not fallback.called and path.read_text() == 'after'


def test_space_budget_excludes_skipped_conflicts(panel, tmp_path):
    from types import SimpleNamespace
    widget, warning = panel
    target = tmp_path / 'out'
    target.mkdir()
    large, small = tmp_path / 'large', tmp_path / 'small'
    large.write_text('large')
    small.write_text('a')
    (target / 'large').write_text('existing')
    widget._resolve_paste_conflict.return_value = ('skip', True)
    with patch.object(ew.shutil, 'disk_usage', return_value=SimpleNamespace(free=2)):
        widget._handle_drop_copy([str(large), str(small)], str(target))
    assert widget._resolve_paste_conflict.call_count == 1 and not warning.called
    assert (target / 'small').read_text() == 'a'
    assert (target / 'large').read_text() == 'existing'


@pytest.mark.parametrize("event", ["retry", "corrupt", "different", "cancel"])
def test_restartable_copy(tmp_path, monkeypatch, event):
    resume = ew.explorer_resume
    cache = tmp_path / 'cache'
    monkeypatch.setattr(resume, '_manifest', lambda *args: cache / 'record')
    monkeypatch.setattr(resume, 'MIN_BYTES', 8)
    monkeypatch.setattr(resume, '_BLOCK', 8)
    src, dst = tmp_path / 'lake', tmp_path / 'copy'
    src.write_bytes(b'abcdefgh0123456789')
    dst.write_bytes(b'previous')
    expected = ew._entry_version(dst)
    request = TransferCancellation()

    def stop(n):
        if n == 16:
            if event == 'cancel':
                request.cancel()
            else:
                raise OSError("interruption")

    with pytest.raises(TransferCancelledError if event == 'cancel' else OSError):
        request.wrap(ew.copy_local_entry)(src, dst, False, stop, expected)
    assert dst.read_bytes() == b'previous'
    assert src.read_bytes() == b'abcdefgh0123456789'
    if event == 'cancel':
        assert not list(tmp_path.glob('.stellar-copy-*'))
        return
    part, = tmp_path.glob('.stellar-copy-*/incoming')
    assert part.stat().st_size == 16
    if event == 'corrupt':
        part.write_bytes(b'x' * 16)
    if event == 'different':
        src.write_bytes(b'updated-version-1234')
    counts = []
    ew.copy_local_entry(src, dst, False, counts.append, expected)
    assert dst.read_bytes() == src.read_bytes()
    assert counts[0] == (16 if event == 'retry' else 8)
    assert not list(tmp_path.glob('.stellar-copy-*'))
    assert not list(cache.iterdir())


def test_operation_indicator_lifecycle(panel):
    widget, _ = panel
    ops = widget.operations
    button = ops.button
    assert button.isHidden()
    ops._populate()
    assert not ops.menu.actions()

    def run():
        assert not button.isHidden() and button.text() == '1'
        job = widget._begin_transfer_job(['apple', 'pear'], header='Fruit')
        ops.watch(job)
        try:
            job.finish_row(0)
            assert button.text() == '50% · 1'
            ops.submit('berries', lambda: pytest.fail("cancelled task ran"))
            assert button.text() == '50% · 2'
            ops.set_compact(True)
            assert not button.text() and '50%' in button.toolTip() and button.width() == 23
            ops.set_compact(False)
            assert button.text() == '50% · 2'
            ops._populate()
            assert all(a.text() != '—' for a in ops.menu.actions())
            job.hide_for_now()
            assert '50%' in widget._transfer_chip.text()
            assert button.text() == '1'
            widget._transfer_chip.click()
            assert widget._transfer_chip.isHidden() and button.text() == '50% · 2'
            ops.cancel(ops.pending[0])
            assert button.text() == '50% · 1'
            job.finish_row(1)
        finally:
            widget._end_transfer_job(job)

    ops.submit('orchard', run)
    assert not button.isHidden() and not button.text() and not button.icon().isNull()
    ops._populate()
    assert any('berries' in action.text() for action in ops.menu.actions())


def test_record_without_transfer_shows_history(panel):
    widget, _ = panel
    widget.operations.record('pear', 'done')
    assert not widget.operations.button.isHidden()
    assert widget.operations.button.accessibleName()


def test_navigation_shortcuts_and_branches(panel, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    widget, _ = panel
    tree = widget.tree_view
    one, two = tmp_path / 'one', tmp_path / 'two'
    one.mkdir()
    two.mkdir()
    widget.show()
    widget.activateWindow()
    tree.setFocus()
    assert QTest.qWaitForWindowActive(widget)
    ctrl = Qt.KeyboardModifier.ControlModifier
    QTest.keyClick(tree, Qt.Key.Key_G, ctrl | Qt.KeyboardModifier.ShiftModifier)
    assert widget.path_edit.hasFocus()
    widget.path_edit.setText('one')
    QTest.keyClick(widget.path_edit, Qt.Key.Key_Return)
    assert widget._current_path == str(one) and tree.hasFocus()
    QTest.keyClick(tree, Qt.Key.Key_BracketLeft, ctrl)
    assert widget._current_path == str(tmp_path)
    QTest.keyClick(tree, Qt.Key.Key_BracketRight, ctrl)
    assert widget._current_path == str(one)

    def history_action(label):
        from i18n import t
        menu = widget._build_path_context_menu(widget._current_path)
        return next(a for a in menu.actions() if a.text().split("\t")[0] == t(label))

    assert widget.back_dir_button.isEnabled() and not widget.forward_dir_button.isEnabled()
    assert not widget.back_dir_button.icon().isNull() and not widget.forward_dir_button.icon().isNull()
    widget.back_dir_button.click()
    assert widget._current_path == str(tmp_path)
    widget.forward_dir_button.click()
    assert widget._current_path == str(one)
    history_action("editor.nav_back").trigger()
    assert widget._current_path == str(tmp_path)
    history_action("editor.nav_forward").trigger()
    assert widget._current_path == str(one)
    history_action("editor.nav_back").trigger()
    widget.set_root_path(str(two))
    assert not history_action("editor.nav_forward").isEnabled()


def test_alt_drag_copy(panel, tmp_path):
    from PyQt6.QtCore import Qt, QUrl, QMimeData, QPointF
    from PyQt6.QtGui import QDropEvent
    widget, warning = panel
    tree = widget.tree_view
    assert tree.autoExpandDelay() == 700
    src = tmp_path / 'map.txt'
    src.write_text('island')
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(src))])

    class Internal(QDropEvent):
        def source(self):
            return tree

    event = Internal(QPointF(-10, -10), Qt.DropAction.MoveAction | Qt.DropAction.CopyAction,
                     mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.AltModifier)
    tree.dropEvent(event)
    assert event.dropAction() == Qt.DropAction.CopyAction and not warning.called
    assert (tmp_path / 'map (1).txt').read_text() == src.read_text()


def test_folder_info_async(panel, tmp_path):
    from threading import Event
    from PyQt6.QtTest import QTest
    widget, _ = panel
    gate = Event()
    with patch.object(ew, 'local_entry_size', side_effect=lambda p: 420 if gate.wait(3) else -1):
        widget._show_file_info(str(tmp_path))
        box, = widget.findChildren(ew.QMessageBox)
        assert box.isVisible() and '…' in box.informativeText()
        gate.set()
        for _ in range(50):
            QTest.qWait(10)
            if '420 B' in box.informativeText():
                break
        assert '420 B' in box.informativeText()
        box.close()


def test_queued_paste_keeps_selection_and_history(panel, tmp_path, files_clipboard):
    from PyQt6.QtTest import QTest
    widget, warning = panel
    target = tmp_path / 'out'
    target.mkdir()
    paths = [tmp_path / name for name in ('oak', 'fir', 'birch', 'elm')]
    for path in paths:
        path.write_text(path.name)

    def enqueue():
        for path in paths:
            files_clipboard.set_items([('local', str(path))], [str(path)])
            widget._clipboard_paste_into(str(target))
        assert len(widget.operations.pending) == 4
        widget.operations._populate()
        widget.operations.cancel(widget.operations.pending[1])
        paths[2].rename(tmp_path / 'saved')
        paths[2].write_text('other')

    widget.operations.submit('busy', enqueue)
    for _ in range(100):
        QTest.qWait(10)
        if not widget.operations.pending:
            break
    assert sorted(p.name for p in target.iterdir()) == ['elm', 'oak']
    assert warning.called and len(widget.operations.history) == 4
    assert 'elm' in widget.operations.history[0][1]
    assert 'birch' in widget.operations.history[1][3]


def test_resume_in_new_process_after_interruption(tmp_path):
    import subprocess
    import sys
    src = tmp_path / 'river.dat'
    dst = tmp_path / 'result.dat'
    block = b'waterfall' * 131072
    with src.open('wb') as stream:
        for _ in range(16):
            stream.write(block)
    worker = """
import os, sys
from pathlib import Path
import explorer_widget as ew
folder = Path(sys.argv[1])
ew.explorer_resume._manifest = lambda *args: folder / 'cache' / 'entry'
counts = []
def report(n):
    counts.append(n)
    if sys.argv[2] == 'stop' and n >= 5 * 1024 * 1024:
        os._exit(73)
ew.copy_local_entry(folder / 'river.dat', folder / 'result.dat', on_bytes=report)
assert counts[0] == 5 * 1024 * 1024, counts
"""
    args = [sys.executable, '-c', worker, str(tmp_path)]
    root = Path(ew.__file__).parent
    assert subprocess.run([*args, 'stop'], cwd=root, timeout=20).returncode == 73
    assert not dst.exists()
    subprocess.run([*args, 'resume'], cwd=root, timeout=20, check=True)
    assert dst.read_bytes() == src.read_bytes()
    assert not list(tmp_path.glob('.stellar-copy-*')) and not list((tmp_path / 'cache').iterdir())


def test_enqueue_during_real_copy(panel, tmp_path):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtTest import QTest
    widget, warning = panel
    src = tmp_path / 'seed'
    src.write_text('new')
    destinations = [tmp_path / name for name in ('first', 'second', 'third')]
    pending = []

    def enqueue():
        for folder in destinations[1:]:
            widget._handle_drop_copy([str(src)], str(folder))
            pending.append(len(widget.operations.pending))

    QTimer.singleShot(0, enqueue)
    widget._handle_drop_copy([str(src)], str(destinations[0]))
    for _ in range(100):
        QTest.qWait(10)
        if not widget.operations.pending:
            break
    assert pending == [1, 2] and not warning.called
    assert all((folder / src.name).read_text() == 'new' for folder in destinations)
    assert [record[3].splitlines()[0] for record in widget.operations.history] == list(map(str, reversed(destinations)))


def test_partial_credit_and_retry_through_progress_dialog(panel, tmp_path, monkeypatch):
    from types import SimpleNamespace
    widget, warning = panel
    resume = ew.explorer_resume
    monkeypatch.setattr(resume, '_manifest', lambda *args: tmp_path / 'cache' / 'entry')
    monkeypatch.setattr(resume, 'MIN_BYTES', 8)
    monkeypatch.setattr(resume, '_BLOCK', 8)
    src = tmp_path / 'ocean.dat'
    src.write_bytes(b'01234567abcdefghAB')
    target = tmp_path / 'out'
    original = resume.RestartableCopy.copy

    def interrupt(self, incoming, report):
        def fail(n):
            report(n)
            raise OSError('test interruption')
        return original(self, incoming, fail)

    with patch.object(resume.RestartableCopy, 'copy', interrupt):
        widget._handle_drop_copy([str(src)], str(target))
    job, = widget.findChildren(ew.explorer_common.TransferProgressDialog)
    assert set(job.failures()) == {0}
    assert not (target / src.name).exists()
    with patch.object(ew.shutil, 'disk_usage', return_value=SimpleNamespace(free=10)):
        job._retry()
    assert not warning.called and (target / src.name).read_bytes() == src.read_bytes()
    assert not list(target.glob('.stellar-copy-*'))


def test_queue_rechecks_drag_destination_and_shutdown(panel, tmp_path):
    from PyQt6.QtTest import QTest
    widget, warning = panel
    source, target = tmp_path / 'shell', tmp_path / 'beach'
    source.write_text('original')
    target.mkdir()

    def enqueue():
        widget._handle_drop_move([str(source)], str(target))
        target.rename(tmp_path / 'former')
        target.mkdir()

    widget.operations.submit('busy', enqueue)
    QTest.qWait(80)
    assert warning.called and not list(target.iterdir()) and source.exists()
    widget.operations.submit('busy', lambda: widget._handle_drop_move([str(source)], str(target)))
    widget.shutdown()
    QTest.qWait(30)
    assert not widget.operations.pending and source.exists() and not list(target.iterdir())
