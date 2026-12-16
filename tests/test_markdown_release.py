"""Exercise editor settings and the same export protocol used by packaged apps."""
from contextlib import closing
import os
from pathlib import Path
import sys
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog
from message_box import MessageBox as QMessageBox

import pytest

import app_config
from file_editor import FileEditorWidget
from markdown_export import PageOptions
from markdown_export_ui import PrintPreview, start_export
from themes import THEMES


@pytest.fixture(scope="session")
def app():
    # Keep a single native event dispatcher alive across test modules.
    return QApplication.instance() or QApplication([])


def test_editor_upgrade_and_restart(tmp_path, monkeypatch, app):
    settings = tmp_path / 'settings.json'
    monkeypatch.setattr(app_config, 'get_config_path', lambda: settings)
    monkeypatch.setattr('file_editor._AUTOSAVE_DIR', str(tmp_path / 'autosave'))
    path = tmp_path / 'orchard.md'
    path.write_text('# Orchard\n\n~~~python\nprint("Pear")\n~~~', encoding='utf-8')
    for stage in ('clean', 'upgrade', 'restart'):
        if stage == 'upgrade':
            assert app_config.update_config({'markdown_reading_style': {'width': 940},
                                             'editor_markdown_word_wrap': 'on'})
        pane = FileEditorWidget(THEMES['深蓝'])
        pane.resize(860, 550)
        pane.show()
        assert pane.open_file(str(path))
        app.processEvents()
        try:
            assert pane._md_browser.code_numbers == (stage == 'restart')
            assert pane._reader_palette == ('paper' if stage == 'restart' else 'inherit_wrap')
            if stage == 'clean':
                continue
            assert pane._md_wrap == 'on'
            QTest.mouseClick(pane.live_btn, Qt.MouseButton.LeftButton)
            QTest.mouseClick(pane.read_btn, Qt.MouseButton.LeftButton)
            QTest.qWait(80)
            assert pane._focus_dialog.isVisible()
            if stage == 'upgrade':
                pane._set_reader_palette('paper')
                pane._show_numbers(True)
            QTest.keyClick(pane._md_browser, Qt.Key.Key_Escape)
            assert pane._md_split and pane._focus_dialog is None
            assert app_config.read_config()['editor_markdown_word_wrap'] == 'on'
        finally:
            pane._stop_watching()
            pane.deleteLater()
            app.processEvents()


def test_export_protocol_and_preview_scrolling(tmp_path, monkeypatch, app):
    import pypdfium2
    monkeypatch.setattr('file_editor._AUTOSAVE_DIR', str(tmp_path / 'autosave'))
    path = tmp_path / 'harvest.md'
    path.write_text('# Orchard\n\n' + 'Pear tree\n\n' * 140, encoding='utf-8')
    pane = FileEditorWidget(THEMES['深蓝'])
    pane.show()
    assert pane.open_file(str(path))
    try:
        with patch.object(QMessageBox, 'warning') as warning:
            for pdf in (True, False):
                target = tmp_path / ('fruit.pdf' if pdf else 'fruit.html')
                executable = os.environ.get('STELLAR_MARKDOWN_EXE')
                with monkeypatch.context() as launch:
                    if executable:
                        assert Path(executable).is_file()
                        launch.setattr(sys, 'frozen', True, raising=False)
                        launch.setattr(sys, 'executable', str(Path(executable).resolve()))
                    start_export(pane, pane, target, pdf, PageOptions())
                for _ in range(800):
                    QTest.qWait(20)
                    if target.exists() or warning.called:
                        break
                warning.assert_not_called()
                assert target.is_file()
                if not pdf:
                    assert 'Orchard' in target.read_text(encoding='utf-8')
                    continue
                with pypdfium2.PdfDocument(target.read_bytes()) as document:
                    assert len(document) > 2
                    with closing(document[0]) as page, closing(page.get_textpage()) as text:
                        assert 'Orchard' in ''.join(text.get_text_range().split())
                    dialog = QDialog(pane)
                    view = PrintPreview(document, dialog)
                    view.resize(430, 550)
                    dialog.show()
                    QTest.qWait(80)
                    view.grab()
                    assert 0 in view.pages
                    QTest.keyClick(view, Qt.Key.Key_End)
                    view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())
                    view.grab()
                    assert len(document) - 1 in view.pages and len(view.pages) <= 2
                    assert not dialog.property('renderError')
                    dialog.close()
                    dialog.deleteLater()
    finally:
        pane._stop_watching()
        pane.deleteLater()
        app.processEvents()
