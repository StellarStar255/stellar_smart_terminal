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


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def pane(tmp_path, app, monkeypatch):
    monkeypatch.setattr('file_editor._AUTOSAVE_DIR', str(tmp_path / 'autosave'))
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
    pane.outline_btn.click()
    pane.outline.query.setText('Harvest')
    QTest.keyClick(pane.outline.query, Qt.Key.Key_Return)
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
    pane.editor.setPlainText('```sh\necho\tpear\n```\n\n```sh\n\techo apple\n```')
    pane._set_md_preview(True)
    QApplication.processEvents()
    view = pane._md_browser
    view.grab()
    with patch.object(QApplication, 'clipboard') as clipboard:
        for index, command in enumerate(['echo\tpear', '\techo apple']):
            button = view._buttons[index]
            assert button.isVisible()
            button.click()
            clipboard.return_value.setText.assert_called_with(command)


def test_follow_ratio_and_independent_scroll(pane, app):
    pane.resize(900, 520)
    e, view = pane.editor, pane._md_browser
    e.setPlainText('\n'.join(f'## Chapter {n}\n\nText {n}\n' for n in range(90)))
    pane.live_btn.click()
    app.processEvents()
    pane._edit_splitter.setSizes([600, 300])
    pane.live_btn.click()
    pane.live_btn.click()
    app.processEvents()
    left, right = pane._edit_splitter.sizes()
    assert abs(left - 2 * right) < 4
    source, preview = e.verticalScrollBar(), view.verticalScrollBar()
    source.setValue(source.maximum())
    QTest.qWait(60)
    assert preview.value() == preview.maximum() > 0
    preview.setValue(100)
    QTest.qWait(60)
    assert source.value() == source.maximum() and preview.value() == 100
    pane.follow_btn.click()
    source.setValue(0)
    QTest.qWait(60)
    assert preview.value() == 100
    pane.follow_btn.click()
    QTest.qWait(60)
    assert preview.value() == 0
    source.setValue(120)
    QTest.qWait(60)
    top = view.cursorRect(view.document().find('Chapter 30')).top()
    assert abs(top) < 40


def test_pending_click_and_checked_tasks(pane):
    e = pane.editor
    e.setPlainText('# Field notes\n\n- [x] Pear\n- [x] Apple\n- [ ] Pine\n\n## Export')
    pane.live_btn.click()
    for word in ('Pear', 'Apple', 'Pine', 'Export'):
        block = pane._md_browser.document().find(word).blockNumber()
        pane._locate_source(block)
        assert word in e.textCursor().block().text()
    e.moveCursor(QTextCursor.MoveOperation.Start)
    e.insertPlainText('## Index\n\nNew paragraph\n\n')
    assert pane._md_live.isActive()
    pane._locate_source(block)
    assert e.textCursor().block().text() == '## Export'


def test_simple_change_skips_full_parse_and_structure_rebuilds(pane):
    e = pane.editor
    e.setPlainText('# Harvest\n\nApples\n\n```python\ncount = 1\n```')
    pane.live_btn.click()
    with patch.object(pane, '_render_md_document', wraps=pane._render_md_document) as parse:
        for key, value in [('Harvest', '秋收'), ('Apples', 'Pears'), ('count = 1', 'count = 2')]:
            cursor = e.document().find(key)
            cursor.insertText(value)
            pane._md_live.stop()
            pane._refresh_live_preview()
            assert value in pane._md_browser.toPlainText()
        parse.assert_not_called()
        e.document().find('Pears').insertText('**Pears**')
        pane._md_live.stop()
        pane._refresh_live_preview()
        parse.assert_called_once()
        assert '**Pears**' not in pane._md_browser.toPlainText()


@pytest.mark.parametrize('mode', ['source', 'preview', 'split'])
def test_focus_reader_search_escape_and_restore(pane, app, mode):
    pane.resize(960, 530)
    if mode == 'preview':
        pane.md_btn.click()
    if mode == 'split':
        pane.live_btn.click()
        pane._edit_splitter.setSizes([600, 350])
    app.processEvents()
    previous = pane._edit_splitter.sizes()
    pane.read_btn.click()
    QTest.qWait(80)
    assert pane._focus_dialog.isVisible()
    assert pane._md_browser.width() <= 940
    assert pane._md_browser.window() is pane._focus_dialog
    pane._open_search()
    pane.search_bar.input.setText('Harvest')
    pane.search_bar._flush_pending()
    assert len(pane._md_browser.extraSelections()) == 1
    QTest.keyClick(pane.search_bar.input, Qt.Key.Key_Escape)
    assert pane.search_bar.isHidden() and pane._focus_dialog
    QTest.keyClick(pane._md_browser, Qt.Key.Key_Escape)
    QTest.qWait(80)
    assert pane._focus_dialog is None
    assert pane._md_split == (mode == 'split')
    assert pane._in_md_preview == (mode != 'source')
    assert pane.editor.isVisible() == (mode != 'preview')
    assert not pane.is_modified()
    if mode == 'split':
        assert abs(pane._edit_splitter.sizes()[0] - previous[0]) < 4
    pane._open_search()
    assert pane.search_bar.window() is pane and pane.search_bar.isVisible()


def test_nested_outline_filter_and_pin(pane, app):
    pane.editor.setPlainText('# A\n\n## B\n\n### C\n\n```sh\n# hidden\n```\n\n# D')
    pane.outline_btn.click()
    tree = pane.outline
    assert len(tree.items) == 4
    assert tree.items[2].parent() is tree.items[1]
    tree.items[0].setExpanded(False)
    tree.pin.click()
    tree.query.setText('C')
    assert tree.items[0].isExpanded() and tree.items[3].isHidden()
    QTest.keyClick(tree.query, Qt.Key.Key_Return)
    assert pane.editor.textCursor().block().text() == '### C'
    assert tree.isVisible()
    tree.query.clear()
    pane.editor.moveCursor(QTextCursor.MoveOperation.End)
    assert tree.tree.currentItem().text(0) == 'D'
    pane.md_btn.click()
    assert tree.isVisible()
    pane.editor.appendPlainText('\n## E')
    app.processEvents()
    assert tree.items[-1].text(0) == 'E'


def test_narrow_table_compacts_then_restores(pane, app):
    pane.resize(355, 550)
    pane.editor.setPlainText('| Name | State | Description | Data | Version |\n'
                             '| --- | --- | --- | --- | --- |\n'
                             '| Apple | Completed | Record | fruit | Final |')
    pane.md_btn.click()
    QTest.qWait(320)
    table = pane._md_tables[0][0]
    compact = table.format().cellPadding()
    assert pane._md_browser.horizontalScrollBar().maximum() == 0
    pane.resize(1000, 550)
    QTest.qWait(320)
    assert table.format().cellPadding() > compact


@pytest.mark.parametrize('before,after', [
    ('- Fruit', '- Fruit\n- '), ('  * Sun', '  * Sun\n  * '),
    ('09) 梨', '09) 梨\n10) '), ('1. [x] Done', '1. [x] Done\n2. [ ] '),
    ('> - [X] 茶', '> - [X] 茶\n> - [ ] '), ('- [ ] ', ''), ('  2. ', '  '),
    ('```python', '```python\n\n```'), ('  ~~~~sh', '  ~~~~sh\n  \n  ~~~~'),
    ('```sh\n- record', '```sh\n- record\n'), ('* * *', '* * *\n'),
    ('```\ntext\n```', '```\ntext\n```\n')])
def test_enter_markdown(pane, before, after):
    e = pane.editor
    e.setPlainText(before)
    e.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(e, Qt.Key.Key_Return)
    assert e.toPlainText() == after
    if before in ('```python', '  ~~~~sh'):
        assert e.textCursor().blockNumber() == 1
    e.undo()
    assert e.toPlainText() == before


def test_existing_fence_and_shift_return(pane):
    e = pane.editor
    e.setPlainText('```python\n```')
    e.moveCursor(QTextCursor.MoveOperation.EndOfBlock)
    QTest.keyClick(e, Qt.Key.Key_Return)
    assert e.toPlainText() == '```python\n\n```'
    e.setPlainText('- Fruit')
    e.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(e, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert e.toPlainText() == '- Fruit\n'


@pytest.mark.parametrize('shortcut,wrapped', [
    ('Ctrl+Shift+S', '~~🍐梨~~'), ('Ctrl+B', '**🍐梨**'), ('Ctrl+I', '*🍐梨*'), ('Ctrl+Shift+C', '`🍐梨`'),
    ('Ctrl+Shift+K', '[🍐梨](https://)')])
def test_format_selection(pane, shortcut, wrapped):
    from PyQt6.QtGui import QKeySequence
    e = pane.editor
    e.setPlainText('🍃 🍐梨 fruit')
    e.setTextCursor(e.document().find('🍐梨'))
    QTest.keySequence(e, QKeySequence(shortcut))
    assert e.toPlainText() == '🍃 ' + wrapped + ' fruit'
    assert e.textCursor().selectedText() == ('https://' if shortcut.endswith('K') else '🍐梨')
    e.undo()
    assert e.toPlainText() == '🍃 🍐梨 fruit'


def test_switch_file_during_reading(pane, tmp_path, app):
    pane.live_btn.click()
    pane.read_btn.click()
    app.processEvents()
    pane._open_search()
    pane.search_bar.input.setText('orchard')
    path = tmp_path / 'fruit.txt'
    path.write_text('pear', encoding='utf8')
    pane.open_file(str(path))
    app.processEvents()
    assert pane._focus_dialog is None
    assert not pane._in_md_preview and not pane._md_split
    assert pane.editor.isVisible() and pane._md_browser.isHidden() is False
    assert not pane._md_browser.isVisible()
    assert pane.search_bar.editor is pane.editor
    assert pane.editor.toPlainText() == 'pear'


def test_actual_drag_restores_ratio(pane, app):
    pane.resize(950, 520)
    with patch('file_editor.app_config.update_config') as save:
        pane.live_btn.click()
        app.processEvents()
        pane._edit_splitter.moveSplitter(600, 1)
        pane.live_btn.click()
        assert save.call_count == 1
        ratio = save.call_args.args[0]['markdown_split_ratio']
        assert .6 < ratio < .7
        pane._md_ratio = None
        with patch('file_editor.app_config.read_config', return_value={'markdown_split_ratio': ratio}):
            pane.live_btn.click()
        assert abs(pane._edit_splitter.sizes()[0] - 600) < 3


def test_non_markdown_and_fenced_code_are_left_alone(pane, tmp_path):
    from PyQt6.QtGui import QKeySequence
    e = pane.editor
    e.setPlainText('```text\nApple\n```')
    e.setTextCursor(e.document().find('Apple'))
    for key in ('Ctrl+B', 'Ctrl+Shift+L', 'Ctrl+Shift+J', 'Ctrl+Shift+S'):
        QTest.keySequence(e, QKeySequence(key))
    assert e.toPlainText() == '```text\nApple\n```'
    path = tmp_path / 'fruit.txt'
    path.write_text('- fruit', encoding='utf8')
    pane.open_file(str(path))
    e.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(e, Qt.Key.Key_Return)
    assert e.toPlainText() == '- fruit\n'


def test_switch_views_without_reparsing_unchanged_markdown(pane, app):
    pane.live_btn.click()
    app.processEvents()
    with patch.object(pane, '_render_md_document', wraps=pane._render_md_document) as parse:
        pane.read_btn.click()
        app.processEvents()
        pane._focus_dialog.reject()
        app.processEvents()
        assert pane._md_split and pane._md_snapshot
        pane.md_btn.click()
        assert pane._in_md_preview and 'Orchard' in pane._md_browser.toPlainText()
        parse.assert_not_called()


def test_pinned_outline_follows_file_and_text_selection(pane, tmp_path):
    pane.outline_btn.click()
    pane.outline.pin.click()
    path = tmp_path / 'index.md'
    path.write_text('# Index\n\nNew title', encoding='utf8')
    pane.open_file(str(path))
    assert pane.outline.isVisible()
    assert pane.outline.entries == [(0, 1, 'Index')]
    pane.outline_btn.click()
    assert not pane.outline.pin.isChecked()


def test_combined_formats_toggle_independently(pane):
    from PyQt6.QtGui import QKeySequence
    e = pane.editor
    e.setPlainText('Sample')
    e.selectAll()
    for key, expected in [('B', '**Sample**'), ('I', '***Sample***'),
                          ('I', '**Sample**'), ('B', 'Sample')]:
        QTest.keySequence(e, QKeySequence('Ctrl+' + key))
        assert e.toPlainText() == expected


def test_click_between_separate_pending_edits(pane):
    e = pane.editor
    e.setPlainText('# Orchard\n\n🍏🍐\n\n## Chapter\n\nSample')
    pane.live_btn.click()
    old_block = pane._md_browser.document().find('Chapter').blockNumber()
    e.moveCursor(QTextCursor.MoveOperation.Start)
    e.insertPlainText('🍏 Box\n\n')
    e.moveCursor(QTextCursor.MoveOperation.End)
    e.insertPlainText('\n\nMore')
    pane._locate_source(old_block)
    assert e.textCursor().block().text() == '## Chapter'


def test_copy_latest_verbatim(pane):
    pane.editor.setPlainText('~~~makefile\n\nall:\n\t@echo old  \n\n~~~')
    pane.live_btn.click()
    QApplication.processEvents()
    view = pane._md_browser
    view.grab()
    pane.editor.document().find('old').insertText('new')
    with patch.object(QApplication, 'clipboard') as clipboard:
        view._buttons[0].click()
        clipboard.return_value.setText.assert_called_once_with('\nall:\n\t@echo new  \n')


def test_repeat_anchor_and_independent_scroll(pane):
    pane.editor.setPlainText(('Tree\n\n' * 24 + '## Harvest\n\n') * 2 + 'End\n\n' * 25)
    pane.live_btn.click()
    QTest.qWait(90)
    bar = pane._md_browser.verticalScrollBar()
    assert pane._md_scroll_to_heading('harvest')
    first = bar.value()
    assert pane._md_scroll_to_heading('harvest-1')
    assert bar.value() > first > 0
    pane.editor.moveCursor(QTextCursor.MoveOperation.Start)
    pane.editor.setFocus()
    QTest.qWait(90)
    bar.setValue(740)
    QTest.keyClicks(pane.editor, 'a')
    QTest.qWait(520)
    assert abs(bar.value() - 740) < 4


def test_relative_markdown_only(pane, tmp_path):
    from PyQt6.QtCore import QUrl
    chapter = tmp_path / 'Apple Guide.markdown'
    chapter.write_text('Tree\n\n' * 25 + '## Harvest\n\n' + 'Fruit\n\n' * 23)
    pane.md_btn.click()
    with patch.object(pane, 'open_file') as opened:
        for link in ('local.sh', 'file:///other.md', '//example.invalid/a.md', '/tmp/test.md'):
            pane._on_md_link_clicked(QUrl(link))
        opened.assert_not_called()
    pane._on_md_link_clicked(QUrl('./Apple%20Guide.markdown#harvest'))
    assert pane._current_file == str(chapter)
    assert pane._in_md_preview and pane._md_browser.verticalScrollBar().value() > 0


@pytest.mark.parametrize('mode', ['preview', 'split', 'focus'])
def test_history_restores_dirty_buffer_and_scroll(pane, tmp_path, mode):
    from PyQt6.QtCore import QUrl
    original = pane._current_file
    other = tmp_path / 'chapter.md'
    other.write_text('Leaf\n\n' * 55 + '## Fruit\n\n' + 'Apple\n\n' * 42)
    content = 'Draft\n\n' * 65
    pane.editor.selectAll()
    pane.editor.insertPlainText(content)
    getattr(pane, {'split': 'live_btn', 'focus': 'read_btn', 'preview': 'md_btn'}[mode]).click()
    QTest.qWait(100)
    view = pane._md_browser
    bar = view.verticalScrollBar()
    bar.setValue(622)
    pane._on_md_link_clicked(QUrl('chapter.md#fruit'))
    QTest.qWait(150)
    assert pane._current_file == str(other)
    y = bar.value()
    assert y > 0
    QTest.keyClick(view, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
    QTest.qWait(120)
    assert pane._current_file == original
    assert pane.editor.toPlainText() == content and pane.is_modified()
    assert bar.value() == 622
    assert pane._md_split == (mode == 'split')
    buttons = pane._focus_nav if mode == 'focus' else pane._nav_buttons
    buttons[1].click()
    QTest.qWait(100)
    assert pane._current_file == str(other) and abs(bar.value() - y) < 3
    if mode == 'focus':
        pane._focus_dialog.reject()
        assert not pane._in_md_preview


def test_markdown_wrap_inheritance(pane, tmp_path):
    from PyQt6.QtWidgets import QPlainTextEdit
    modes = QPlainTextEdit.LineWrapMode
    with patch('app_config.get_config_path', return_value=tmp_path / 'config.json'):
        pane.set_word_wrap(False)
        pane._set_md_wrap('on')
        assert pane.editor.lineWrapMode() == modes.WidgetWidth
        fresh = FileEditorWidget(THEMES['深蓝'])
        fresh.open_file(str(tmp_path / 'orchard.md'))
        assert fresh.editor.lineWrapMode() == modes.WidgetWidth
        fresh._stop_watching()
        fresh.deleteLater()
        path = tmp_path / 'plain.txt'
        path.write_text('Tree')
        pane.open_file(str(path))
        assert pane.editor.lineWrapMode() == modes.NoWrap
        pane.open_file(str(tmp_path / 'orchard.md'))
        assert pane.editor.lineWrapMode() == modes.WidgetWidth
        pane._set_md_wrap('off')
        pane.set_word_wrap(True)
        assert pane.editor.lineWrapMode() == modes.NoWrap
        pane._set_md_wrap('inherit')
        assert pane.editor.lineWrapMode() == modes.WidgetWidth


def test_list_task_fence_edit(pane):
    from PyQt6.QtGui import QKeySequence
    e = pane.editor
    e.setPlainText('10. Fruit\n- 🍐')
    e.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(e, Qt.Key.Key_Tab)
    assert e.toPlainText().endswith('\n    - 🍐')
    QTest.keyClick(e, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
    assert e.toPlainText().endswith('\n- 🍐')
    e.selectAll()
    QTest.keySequence(e, QKeySequence('Ctrl+Shift+L'))
    assert e.toPlainText() == '10. [ ] Fruit\n- [ ] 🍐'
    QTest.keySequence(e, QKeySequence('Ctrl+Shift+L'))
    assert e.toPlainText() == '10. Fruit\n- 🍐'
    e.setPlainText('🍐\ninline ``` text')
    e.selectAll()
    QTest.keySequence(e, QKeySequence('Ctrl+Shift+J'))
    assert e.toPlainText() == '````\n🍐\ninline ``` text\n````'
    e.undo()
    assert e.toPlainText() == '🍐\ninline ``` text'


def test_image_viewer_and_original_actions(pane, tmp_path):
    from PyQt6.QtCore import QPoint, QPointF
    from PyQt6.QtGui import QImage, QWheelEvent
    from PyQt6.QtWidgets import QMenu
    from markdown_browser import MarkdownImageViewer
    image = QImage(1830, 820, QImage.Format.Format_RGB32)
    image.fill(QColor('#449988'))
    path = tmp_path / 'spring tree.png'
    assert image.save(str(path))
    pane.editor.setPlainText('Leaf\n\n' * 18 + '![Tree](spring%20tree.png)\n\n' + 'A\n\n' * 18)
    pane.md_btn.click()
    QTest.qWait(180)
    view = pane._md_browser
    cursor = view.document().find('\ufffc')
    bar = view.verticalScrollBar()
    bar.setValue(bar.value() + view.cursorRect(cursor).top() - 14)
    y = bar.value()
    assert y > 0
    point = QPoint(60, 55)
    assert view.image_at(point)
    assert view.image_at(QPoint(view.viewport().width() - 55, 55))
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    QTest.qWait(80)
    dialog = pane.findChild(MarkdownImageViewer)
    assert dialog and dialog.isVisible()
    canvas = dialog.canvas
    scale = canvas.transform().m11()
    assert 0 < scale < 1
    wheel = QWheelEvent(QPointF(point), QPointF(canvas.mapToGlobal(point)), QPoint(),
                        QPoint(0, 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                        Qt.ScrollPhase.ScrollUpdate, False)
    QApplication.sendEvent(canvas.viewport(), wheel)
    assert canvas.transform().m11() > scale
    canvas.set_zoom(2)
    pan = canvas.horizontalScrollBar()
    pan.setValue(pan.maximum() // 2)
    before = pan.value()
    middle = canvas.viewport().rect().center()
    QTest.mousePress(canvas.viewport(), Qt.MouseButton.LeftButton, pos=middle)
    QTest.mouseMove(canvas.viewport(), middle - QPoint(50, 0))
    QTest.mouseRelease(canvas.viewport(), Qt.MouseButton.LeftButton, pos=middle - QPoint(50, 0))
    assert pan.value() > before
    menu = QMenu(dialog)
    pane._md_image_actions(menu, str(path))
    with patch.object(QApplication, 'clipboard') as cb, patch(
            'file_editor.QDesktopServices.openUrl') as opened, patch(
                'pasted_images_dialog._reveal_in_file_manager') as reveal:
        for action in menu.actions():
            action.trigger()
        assert cb.return_value.setImage.call_args.args[0].size() == image.size()
        assert opened.call_args.args[0].toLocalFile() == str(path)
        reveal.assert_called_once_with(str(path))
    QTest.keyClick(canvas, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert pane.findChild(MarkdownImageViewer) is None or not dialog.isVisible()
    assert bar.value() == y


def test_click_relative_link_and_branch_history(pane, tmp_path):
    from PyQt6.QtCore import QPoint, QUrl
    chapter = tmp_path / 'spring.md'
    chapter.write_text('Leaf\n\n' * 30 + '## Notes\n\n' + 'Fruit\n\n' * 20)
    pane.editor.setPlainText('[Spring](spring.md#notes)\n\n' + 'Tree\n\n' * 30 + '## Harvest')
    pane.live_btn.click()
    QTest.qWait(70)
    view = pane._md_browser
    point = view.cursorRect(view.document().find('Spring')).center() - QPoint(5, 0)
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    QTest.qWait(80)
    assert pane._current_file == str(chapter)
    assert view.verticalScrollBar().value() > 0
    pane._nav_buttons[0].click()
    assert pane._nav_buttons[1].isEnabled()
    pane._on_md_link_clicked(QUrl('#harvest'))
    assert not pane._nav_buttons[1].isEnabled()


def test_task_insertion_and_selected_list_indent(pane):
    from PyQt6.QtGui import QKeySequence
    e = pane.editor
    e.clear()
    QTest.keySequence(e, QKeySequence('Ctrl+Shift+L'))
    QTest.keyClicks(e, 'Plant')
    assert e.toPlainText() == '- [ ] Plant'
    e.setPlainText('- [x] Pear\n- Apple\nEnd')
    cursor = e.textCursor()
    cursor.setPosition(e.document().findBlockByNumber(2).position(), QTextCursor.MoveMode.KeepAnchor)
    e.setTextCursor(cursor)
    QTest.keyClick(e, Qt.Key.Key_Tab)
    assert e.toPlainText() == '  - [x] Pear\n  - Apple\nEnd'
    QTest.keyClick(e, Qt.Key.Key_Backtab)
    assert e.toPlainText() == '- [x] Pear\n- Apple\nEnd'
