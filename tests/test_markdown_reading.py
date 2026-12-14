"""Exercise the actual Qt editor with synthetic documents and isolated data."""
from unittest.mock import patch

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QTextCursor, QTextFormat
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from editor_highlighting import code_background, syntax_formats
from file_editor import FileEditorWidget
from themes import THEMES, _rel_luminance


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def pane(tmp_path, app):
    widget = FileEditorWidget(THEMES['深蓝'])
    widget.resize(480, 530)
    widget.show()
    path = tmp_path / 'orchard.md'
    path.write_text('# Orchard\n\n> Apples\n\n## Harvest\n\n```python\n'
                    'def pick():\n    return "Apples"\n```\n', encoding='utf8')
    widget.open_file(str(path))
    app.processEvents()
    yield widget
    widget._stop_watching()
    widget.deleteLater()
    app.processEvents()


def test_contrast_and_live_theme(pane):
    def light(c):
        return _rel_luminance(*c.getRgbF()[:3]) + .05

    pane._set_md_preview(True)
    for theme in THEMES.values():
        pane.apply_theme(theme)
        for preview in (True, False):
            bg = light(code_background(theme) if preview else QColor(theme['terminal_bg']))
            for fmt in vars(syntax_formats(theme, preview)).values():
                if fmt.hasProperty(QTextFormat.Property.ForegroundBrush):
                    fg = light(fmt.foreground().color())
                    assert max(fg, bg) / min(fg, bg) >= 4.5
        heading = pane._md_browser.document().begin().begin().fragment()
        assert heading.charFormat().foreground().color() == QColor(theme['text'])
    assert not pane.is_modified()
    assert len(pane.editor.document().findBlockByNumber(7).layout().formats()) >= 2


def test_search_and_replace_target(pane):
    pane._set_md_preview(True)
    pane._open_search()
    bar = pane.search_bar
    bar.input.setText('Apples')
    bar._flush_pending()
    assert pane._in_md_preview and len(pane._md_browser.extraSelections()) == 2
    pane._find_next_or_open()
    assert pane._md_browser.textCursor().selectedText() == 'Apples'
    bar.toggle_replace_btn.click()
    assert not pane._in_md_preview and bar.editor is pane.editor
    assert bar.input.text() == 'Apples'
    assert not pane._md_browser.extraSelections()


@pytest.mark.parametrize('prefix', ['', '# Orchard\n\n'])
def test_code_button_and_wrapping(pane, prefix):
    code = 'def collect():\n    return "' + 'fruit' * 50 + '"'
    pane.editor.setPlainText(prefix + '```python\n' + code + '\n```\n\nEnd')
    pane._set_md_preview(True)
    QApplication.processEvents()
    view = pane._md_browser
    view.grab()
    assert view.horizontalScrollBar().maximum() == 0
    button = view._buttons[0]
    assert button.isVisible() and 'python' in button.text()
    with patch.object(QApplication, 'clipboard') as clipboard:
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        clipboard.return_value.setText.assert_called_once_with(code)


def test_live_edit_navigation_and_switch(pane, tmp_path):
    from PyQt6.QtWidgets import QMenu
    pane.resize(940, 580)
    pane.live_btn.click()
    QApplication.processEvents()
    view = pane._md_browser
    assert pane._md_split and view.isVisible() and pane.editor.isVisible()
    assert abs(view.width() - pane.editor.width()) < 10
    pane.editor.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClicks(pane.editor, 'Pear')
    assert pane._md_live.isActive()
    QTest.qWait(380)
    assert 'Pear' in view.toPlainText()
    with patch.object(QMenu, 'exec',
                      new=lambda menu, pos: menu.actions()[1]):
        pane._show_outline()
    assert pane.editor.textCursor().blockNumber() == 4
    cursor = view.document().find('return')
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.ControlModifier, view.cursorRect(cursor).center())
    assert pane.editor.textCursor().blockNumber() == 8
    assert pane._md_split
    view.setFocus()
    QApplication.processEvents()
    pane._open_search()
    assert pane.search_bar.editor is view
    pane._open_search_with_replace()
    assert pane._md_split and pane.search_bar.editor is pane.editor
    pane.search_bar.close_search()
    pane.editor.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClicks(pane.editor, 's')
    original = pane.editor.toPlainText()
    assert pane._md_live.isActive()
    path = tmp_path / 'pear.txt'
    path.write_text('Pear', encoding='utf8')
    assert pane.open_file(str(path))
    assert not pane._md_live.isActive() and not pane._md_split and not view.isVisible()
    assert pane.open_file(str(tmp_path / 'orchard.md'))
    assert pane.editor.toPlainText() == original and pane.is_modified()
    assert not pane._in_md_preview


def test_preview_to_split_and_source(pane):
    pane.md_btn.click()
    pane.live_btn.click()
    pane.md_btn.click()
    assert not pane._md_split and pane._in_md_preview
    view = pane._md_browser
    assert view.isVisible() and not pane.editor.isVisible()
    cursor = view.document().find('Harvest')
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.ControlModifier, view.cursorRect(cursor).center())
    QApplication.processEvents()
    assert pane.editor.isVisible() and pane.editor.textCursor().blockNumber() == 4
    assert not pane.is_modified()


def test_adjacent_fences_copy_independently(pane):
    pane.editor.setPlainText('```sh\necho pear\n```\n\n```sh\necho apple\n```')
    pane._set_md_preview(True)
    QApplication.processEvents()
    view = pane._md_browser
    view.grab()
    with patch.object(QApplication, 'clipboard') as clipboard:
        for index, command in enumerate(['echo pear', 'echo apple']):
            button = view._buttons[index]
            assert button.isVisible()
            button.click()
            clipboard.return_value.setText.assert_called_with(command)
