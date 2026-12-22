"""Exercise the Explorer -> editor path across independent windows."""
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from main_window import MainWindow
from message_box import MessageBox


@pytest.fixture(scope='session')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def windows(app, tmp_path, monkeypatch):
    monkeypatch.setattr('file_editor._AUTOSAVE_DIR', str(tmp_path / 'recovery'))
    owner, other = MainWindow(), MainWindow()
    panel = owner._ensure_explorer_panel()
    panel.set_root_path(str(tmp_path))
    for win in (owner, other):
        win.editor_area.set_auto_save_enabled(False)
    with patch.object(MessageBox, 'warning') as warn:
        yield panel, owner.editor_area, other.editor_area, warn
    for win in (owner, other):
        win._force_closing = True
        win.close()
        win.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


@pytest.mark.parametrize('action', ['cut', 'folder', 'drag', 'rename'])
def test_move_between_windows(windows, tmp_path, action):
    panel, first, second, warn = windows
    folder = tmp_path / 'orchard'
    folder.mkdir()
    src = folder / 'fruit.txt'
    src.write_text('pear')
    target = tmp_path / 'market'
    target.mkdir()
    extra = tmp_path / 'other.txt'
    extra.write_text('extra')
    for area in (first, second):
        assert area.open_file_in_active(str(src))
    pane = second.active_pane
    second.split_pane(pane, Qt.Orientation.Horizontal)
    pane.editor.insertPlainText('green ')
    pane._autosave_tick()
    assert pane.open_file(str(extra))
    dst = target / src.name
    if action == 'drag':
        panel._handle_drop_move([str(src)], str(target))
        assert str(dst) in pane._buffers
        panel._undo_drop_move()
        dst = src
    elif action == 'rename':
        folder.rename(tmp_path / 'stand')
        panel._on_model_file_renamed(str(tmp_path), folder.name, 'stand')
        dst = tmp_path / 'stand' / src.name
    else:
        path = folder if action == 'folder' else src
        panel._clipboard_paste_into(str(target), items=[('local', str(path))], move_mode=True)
        if action == 'folder':
            dst = target / folder.name / src.name
    editors = [first.active_pane, *(p for p in second._panes if p is not pane)]
    # A late rename notification can remove the watch and start the 150 ms
    # recovery timer near the end of the initial event-processing window.
    QTest.qWait(200)
    deadline = time.monotonic() + 3
    while any(editor._external_change_timer and editor._external_change_timer.isActive()
              for editor in editors):
        assert time.monotonic() < deadline, "file watcher did not settle after move"
        QTest.qWait(10)
    assert not warn.called
    assert not src.exists() or dst == src
    assert str(dst) in pane._buffers and pane._buffers[str(dst)].dirty
    assert Path(pane._backup_paths(str(dst))[0]).exists()
    for editor in editors:
        assert Path(editor.get_current_file()) == dst
        assert dst in map(Path, editor._file_watcher.files())
    second.set_auto_save_enabled(True)
    assert second.auto_save_all_dirty() == 1
    assert dst.read_text() == 'green pear'
    assert dst == src or not src.exists()
    assert pane.open_file(str(dst))
    pane.editor.undo()
    assert pane.editor.toPlainText() == 'pear'


def test_move_over_open_target(windows, tmp_path):
    panel, first, second, warn = windows
    src = tmp_path / 'fruit.txt'
    dst = tmp_path / 'market' / src.name
    dst.parent.mkdir()
    for area, path in ((first, src), (second, dst)):
        path.write_text(path.parent.name)
        assert area.open_file_in_active(str(path))
        area.active_pane.editor.insertPlainText('draft ')
    with patch.object(panel, '_resolve_paste_conflict', return_value=('overwrite', False)):
        panel._clipboard_paste_into(str(dst.parent), items=[('local', str(src))], move_mode=True)
    assert warn.called
    for area, path in ((first, src), (second, dst)):
        assert path.read_text() == path.parent.name
        assert area.active_pane.editor.toPlainText() == 'draft ' + path.parent.name
        assert area.active_pane.is_modified()


@pytest.mark.parametrize('action', ['cancel', 'recreate', 'save_as', 'occupied', 'parent'])
def test_missing_file_manual_save(windows, tmp_path, action):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QFileDialog
    from i18n import t

    panel, first, second, warn = windows
    folder = tmp_path / 'orchard'
    folder.mkdir()
    path = folder / 'notes.txt'
    path.write_bytes(b'pear\r\n')
    assert second.open_file_in_active(str(path))
    pane = second.active_pane
    pane.editor.insertPlainText('green ')
    path.unlink()
    if action == 'parent':
        folder.rmdir()
    panel.file_deleted.emit(str(folder if action == 'parent' else path))
    assert pane._file_missing
    second.set_auto_save_enabled(True)
    assert second.auto_save_all_dirty() == 0
    assert not path.exists()
    backup = Path(pane._backup_paths(str(path))[0])
    assert backup.exists()
    alternate = tmp_path / 'saved.txt'
    B = MessageBox.StandardButton
    seen = []

    def choose():
        box = QApplication.activeModalWidget()
        if not isinstance(box, MessageBox):
            return
        seen.append((box.defaultButton() == box.button(B.Cancel),
                     box.button(B.Yes).isEnabled(), box.button(B.No).text()))
        if action == 'occupied':
            path.write_text('other writer')
        button = {'save_as': B.No, 'parent': B.No, 'cancel': B.Cancel}.get(action, B.Yes)
        box.button(button).click()

    QTimer.singleShot(30, choose)
    with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(alternate), '')):
        saved = pane.save_file()
    assert seen == [(True, action != 'parent', t('explorer.save_as'))]
    if action in ('cancel', 'occupied'):
        assert not saved and backup.exists() and pane.is_modified()
        assert pane.editor.toPlainText() == 'green pear\n'
        if action == 'occupied':
            assert path.read_text() == 'other writer'
            assert warn.called
        else:
            assert not path.exists()
        return
    result = path if action == 'recreate' else alternate
    assert saved and not backup.exists() and not pane.is_modified()
    assert result.read_bytes() == b'green pear\r\n'
    assert Path(pane.get_current_file()) == result
    assert result in map(Path, pane._file_watcher.files())
    assert not pane._file_missing
    if result == alternate:
        assert not path.exists()


def test_missing_background_and_external_delete(windows, tmp_path):
    panel, first, second, warn = windows
    src, active = tmp_path / 'fruit.txt', tmp_path / 'other.txt'
    for path in (src, active):
        path.write_text('pear')
        assert first.open_file_in_active(str(path))
        first.active_pane.editor.insertPlainText('green ')
    pane = first.active_pane
    first.set_auto_save_enabled(True)
    src.unlink()
    active.unlink()
    assert first.auto_save_all_dirty() == 0
    assert not warn.called
    QTest.qWait(220)
    assert pane.is_modified() and pane._buffers[str(src)].dirty
    for path in (src, active):
        assert not path.exists()
        assert Path(pane._backup_paths(str(path))[0]).exists()
    assert pane.open_file(str(src))
    assert pane.editor.toPlainText() == 'green pear'
    assert pane._file_missing


def test_cut_batch_undo_respects_moves_and_drafts(windows, tmp_path):
    from PyQt6.QtGui import QKeySequence
    panel, first, second, warn = windows
    target = tmp_path / 'stall'
    target.mkdir()
    paths = [tmp_path / 'pear', tmp_path / 'plum']
    for path in paths:
        path.write_text('base')
        assert second.open_file_in_active(str(path))
        second.active_pane.editor.insertPlainText('draft ')
    panel._clipboard_paste_into(str(target), items=[('local', str(p)) for p in paths], move_mode=True)
    pane = second.active_pane
    assert [Path(p) for p in pane._tab_paths()] == [target / p.name for p in paths]
    assert len(panel._move_history) == 1
    QTest.keySequence(panel.tree_view, QKeySequence(QKeySequence.StandardKey.Undo))
    assert not warn.called and not panel._move_history
    assert [Path(p) for p in pane._tab_paths()] == paths
    assert all(p.read_text() == 'base' for p in paths)
    QTest.keySequence(panel.tree_view, QKeySequence("Ctrl+Shift+Z"))
    assert [Path(p) for p in pane._tab_paths()] == [target / p.name for p in paths]
    panel._undo_drop_move()
    assert [Path(p) for p in pane._tab_paths()] == paths
    second.set_auto_save_enabled(True)
    assert second.auto_save_all_dirty() == 2
    assert all(p.read_text() == 'draft base' for p in paths)
    assert not list(target.iterdir())


def test_open_target_during_move_preserves_both_buffers(windows, tmp_path):
    panel, first, second, warn = windows
    src, dst = tmp_path / 'pear', tmp_path / 'plum'
    for file in (src, dst):
        file.write_text(file.name)
        assert second.open_file_in_active(str(file))
        second.active_pane.editor.insertPlainText('draft ')
    src.replace(dst)
    panel.file_renamed.emit(str(src), str(dst))
    pane = second.active_pane
    assert len(set(pane._tab_paths())) == 2
    second.set_auto_save_enabled(True)
    assert second.auto_save_all_dirty() == 0
    assert dst.read_text() == 'pear' and not src.exists()
    for file in (src, dst):
        assert pane.open_file(str(file))
        assert pane.editor.toPlainText() == 'draft ' + file.name
        assert pane.is_modified()


def test_folder_opened_via_another_parent_path(windows, tmp_path):
    panel, first, second, warn = windows
    folder = tmp_path / 'garden'
    folder.mkdir()
    alias = tmp_path / 'shortcut'
    try:
        alias.symlink_to(folder, target_is_directory=True)
    except OSError:
        pytest.skip('directory symlinks unavailable')
    src = folder / 'basket'
    src.mkdir()
    (src / 'notes.txt').write_text('pear')
    path = str(alias / src.name / 'notes.txt')
    assert second.open_file_in_active(path)
    panel.set_editing_file(path)
    dst = folder / 'stand'
    src.rename(dst)
    panel.file_renamed.emit(str(src), str(dst))
    assert Path(second.active_pane.get_current_file()) == dst / 'notes.txt'
    assert Path(panel._editing_file) == dst / 'notes.txt'


def test_deleted_during_autosave(windows, tmp_path):
    panel, first, second, warn = windows
    src = tmp_path / 'apple.txt'
    src.write_text('red')
    assert second.open_file_in_active(str(src))
    pane = second.active_pane
    pane.editor.insertPlainText('dark ')
    write = pane._atomic_write_bytes

    def delete_before_publish(*args, **kwargs):
        src.unlink()
        return write(*args, **kwargs)

    with patch.object(pane, '_atomic_write_bytes', delete_before_publish):
        assert not pane.auto_save_if_dirty()
    assert not src.exists() and pane.is_modified() and not warn.called
