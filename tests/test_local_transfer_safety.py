import os
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication

import explorer_widget as ew
from ssh_process_io import TransferCancellation, TransferCancelledError


@pytest.fixture
def panel(tmp_path):
    app = QApplication.instance() or QApplication([])
    widget = ew.ExplorerPanel()
    widget.set_root_path(str(tmp_path))
    with patch.object(widget, '_resolve_paste_conflict', return_value=('overwrite', False)), \
            patch.object(ew.QMessageBox, 'warning') as warning:
        yield widget, warning
    widget.deleteLater()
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
