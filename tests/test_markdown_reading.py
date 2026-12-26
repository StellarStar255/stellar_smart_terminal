"""Exercise the actual Qt editor with synthetic documents and isolated data."""
from pathlib import Path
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
    import re

    def light(c):
        return _rel_luminance(*c.getRgbF()[:3]) + .05

    pane._set_md_preview(True)
    for theme in THEMES.values():
        pane.apply_theme(theme)
        for widget in (pane.editor, pane._md_browser, pane.status, pane._format_bar):
            css = widget.styleSheet()
            pairs = re.findall(r'selection-background-color:\s*(#[0-9a-fA-F]{6});\s*selection-color:\s*(#\w+)', css)
            pairs += re.findall(r'QPushButton:hover\s*\{\s*background:\s*(#[0-9a-fA-F]{6});\s*color:\s*(#\w+)', css)
            assert pairs
            for bg_color, fg_color in pairs:
                fg, bg = light(QColor(fg_color)), light(QColor(bg_color))
                assert max(fg, bg) / min(fg, bg) >= 4.5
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
    # The preview debounce adapts to the previous render (up to 4 s).
    for _ in range(250):
        if 'Pear' in view.toPlainText():
            break
        QTest.qWait(20)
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


def _settle(pane):
    """Wait for queued layout, scroll and image work, including chained timers."""
    from time import monotonic
    deadline = monotonic() + 4
    timers = (pane._md_adjust, pane._md_live, pane._md_follow, pane._md_refit_timer, pane._image_timer)
    while True:
        QTest.qWait(30)
        if not any(timer.isActive() for timer in timers):
            return
        assert monotonic() < deadline, 'Markdown layout did not settle'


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
    _settle(pane)
    source.setValue(source.maximum())
    _settle(pane)
    assert preview.value() == preview.maximum() > 0
    preview.setValue(100)
    _settle(pane)
    assert source.value() == source.maximum() and preview.value() == 100
    pane.follow_btn.click()
    source.setValue(0)
    _settle(pane)
    assert preview.value() == 100
    pane.follow_btn.click()
    _settle(pane)
    assert preview.value() == 0
    source.setValue(120)
    _settle(pane)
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
    _settle(pane)
    table = pane._md_tables[0][0]
    compact = table.format().cellPadding()
    view = pane._md_browser
    assert view.horizontalScrollBar().maximum() == 0, (
        view.viewport().size(), view.document().size(), table.format().width().rawValue(),
        compact, pane._md_tables[0][1], view.document().documentLayout().frameBoundingRect(table))
    pane.resize(1000, 550)
    _settle(pane)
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
    _settle(pane)
    bar = pane._md_browser.verticalScrollBar()
    assert pane._md_scroll_to_heading('harvest')
    first = bar.value()
    assert pane._md_scroll_to_heading('harvest-1')
    assert bar.value() > first > 0
    pane.editor.moveCursor(QTextCursor.MoveOperation.Start)
    pane.editor.setFocus()
    _settle(pane)
    bar.setValue(740)
    QTest.keyClicks(pane.editor, 'a')
    _settle(pane)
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
        assert Path(opened.call_args.args[0].toLocalFile()) == path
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


def test_navigation_reflow_and_tab_switch(pane, tmp_path):
    from PyQt6.QtCore import QPoint, QUrl
    pane.resize(1000, 560)
    original = pane._current_file
    pane.editor.setPlainText(''.join(f'## Orchard {n}\n\n' + 'Pear trees grow here. ' * 14 +
                                     '\n\n' for n in range(45)))
    for name in ['spring.md', 'notes.txt']:
        (tmp_path / name).write_text('Notes')
    pane.md_btn.click()
    QTest.qWait(60)
    pane._md_scroll_to_heading('orchard-20')
    pane._on_md_link_clicked(QUrl('spring.md'))
    pane.open_file(str(tmp_path / 'notes.txt'))
    assert pane._nav_buttons[0].isHidden()
    pane.open_file(str(tmp_path / 'spring.md'))
    pane.resize(480, 560)
    QTest.qWait(80)
    pane._nav_buttons[0].click()
    QTest.qWait(90)
    assert pane._current_file == original
    assert pane._md_browser.cursorForPosition(QPoint(15, 23)).block().text() == 'Orchard 20'


def test_quoted_ordered_and_loose_tasks(pane):
    from PyQt6.QtGui import QKeySequence
    e = pane.editor
    e.setPlainText('10. Plant\n    - Pear\n    - Apple')
    e.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(e, Qt.Key.Key_Backtab)
    assert e.toPlainText().endswith('\n- Apple')
    e.setPlainText('> - Pear\n> - Apple')
    e.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(e, Qt.Key.Key_Backtab)
    assert e.toPlainText().endswith('\n> - Apple')
    e.setPlainText('- [x] Pear\n\n- [ ] Apple')
    e.selectAll()
    QTest.keySequence(e, QKeySequence('Ctrl+Shift+L'))
    assert e.toPlainText() == '- Pear\n\n- Apple'


@pytest.mark.parametrize('mode', ['live_btn', 'md_btn', 'read_btn'])
def test_click_task_and_undo(pane, mode):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QKeySequence
    source = '- [ ] Pear\n- [ ] Pear\n\n```\n- [x] Pear\n```'
    pane.editor.setPlainText(source)
    getattr(pane, mode).click()
    QTest.qWait(80)
    view = pane._md_browser
    block = view.document().findBlockByNumber(1)
    rect = view.cursorRect(QTextCursor(block))
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center() - QPoint(12, 0))
    assert pane.editor.toPlainText().startswith('- [ ] Pear\n- [x] Pear')
    QTest.keySequence(view, QKeySequence.StandardKey.Undo)
    assert pane.editor.toPlainText() == source
    if pane._focus_dialog:
        pane._focus_dialog.reject()


def test_fold_copy_and_progress(pane):
    code = '\n'.join('tree = ' + str(n) for n in range(80))
    pane.editor.setPlainText('# Orchard\n\n```python\n' + code + '\n```\n\n## Apple\n\n' + 'A\n\n' * 40)
    pane.md_btn.click()
    view = pane._md_browser
    QTest.qWait(60)
    view.grab()
    bar = view.verticalScrollBar()
    height = bar.maximum()
    fold = view._fold_buttons[0]
    assert fold.isVisible() and '80' in fold.text()
    fold.click()
    QTest.qWait(70)
    assert bar.maximum() < height - 500
    with patch.object(QApplication, 'clipboard') as cb:
        view._buttons[0].click()
        cb.return_value.setText.assert_called_once_with(code)
    fold.click()
    QTest.qWait(60)
    assert bar.maximum() == height
    bar.setValue(bar.maximum())
    assert '100%' in view.progress.text() and 'Apple' in view.progress.text()
    view.progress.click()
    assert bar.value() == 0


def test_wide_table_copy(pane):
    from PyQt6.QtWidgets import QMenu
    cells = ['Tree' + str(n) for n in range(10)]
    pane.editor.setPlainText('|'.join(cells) + '\n' + '|'.join(['---'] * 10) + '\n' + '|'.join(cells))
    pane.md_btn.click()
    QTest.qWait(180)
    assert pane._md_browser.horizontalScrollBar().maximum() > 0
    menu = QMenu(pane)
    pane._table_actions(menu, pane._md_browser.document().find('Tree2'))
    with patch.object(QApplication, 'clipboard') as cb:
        menu.actions()[-2].trigger()
        cb.return_value.setText.assert_called_with('Tree2')
        menu.actions()[-1].trigger()
        cb.return_value.setText.assert_called_with('\n'.join(['\t'.join(cells)] * 2))


def test_relink_image(pane, tmp_path):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QImage
    target = tmp_path / 'apple tree.png'
    img = QImage(30, 40, QImage.Format.Format_RGB32)
    img.fill(QColor('#556688'))
    assert img.save(str(target))
    text = '🍐 ![Pear](tree.png)\n\n`![Pear](tree.png)`'
    pane.editor.setPlainText(text)
    pane.md_btn.click()
    QTest.qWait(70)
    view = pane._md_browser
    cursor = view.document().find('tree.png')
    point = view.cursorRect(cursor).center() - QPoint(5, 0)
    assert view.anchorAt(point)
    with patch('file_editor.QFileDialog.getOpenFileName', return_value=(str(target), '')):
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert pane.editor.toPlainText() == text.replace('tree.png', 'apple%20tree.png', 1)
    pane.editor.undo()
    assert pane.editor.toPlainText() == text


def test_floating_format_toolbar(pane, app):
    app.setActiveWindow(pane)
    e = pane.editor
    e.setFocus()
    assert QTest.qWaitForWindowActive(pane, 2000)
    assert e.hasFocus()
    e.setTextCursor(e.document().find('Apples'))
    # The toolbar is debounced and waits for mouse release before appearing.
    for _ in range(100):
        if pane._format_bar.isVisible():
            break
        QTest.qWait(20)
    assert pane._format_bar.isVisible(), (e.hasFocus(), app.mouseButtons(), pane._format_timer.isActive())
    pane._format_buttons['bold'].click()
    assert '**Apples**' in e.toPlainText()
    e.moveCursor(QTextCursor.MoveOperation.End)
    assert pane._format_bar.isHidden()


def test_image_cache_tracks_viewport(pane, tmp_path):
    from PyQt6.QtGui import QImage, QTextDocument
    from PyQt6.QtCore import QUrl
    image = QImage(800, 550, QImage.Format.Format_RGB32)
    for n in range(24):
        image.fill(QColor(n + 20, 70, 100))
        assert image.save(str(tmp_path / f'tree{n}.png'))
    pane.editor.setPlainText(''.join(f'![Tree](tree{n}.png)\n\n' for n in range(24)))
    pane.md_btn.click()
    _settle(pane)
    view = pane._md_browser
    doc = view.document()
    bar = view.verticalScrollBar()
    maximum = bar.maximum()
    assert maximum > 1000
    for index in (0, 23, 0):
        bar.setValue(maximum if index else 0)
        _settle(pane)
        assert 0 < len(pane._md_img_cache) < 12
        assert bar.maximum() == maximum
        url = doc.baseUrl().resolved(QUrl(f'tree{index}.png'))
        found = doc.resource(QTextDocument.ResourceType.ImageResource, url)
        assert found.width() > 1 and found.pixelColor(3, 3).red() == 20 + index
        other = doc.baseUrl().resolved(QUrl(f'tree{23-index}.png'))
        assert doc.resource(QTextDocument.ResourceType.ImageResource, other).width() == 1


def test_incremental_batch_is_atomic(pane):
    e = pane.editor
    e.setPlainText('# Orchard\n\nOne tree.\n\nTwo trees.\n\nThree trees.')
    pane.live_btn.click()
    with patch.object(pane, '_render_md_document', wraps=pane._render_md_document) as render:
        for word in ('One', 'Two', 'Three'):
            e.document().find(word).insertText(word + ' green')
        pane._md_live.stop()
        pane._refresh_live_preview()
        render.assert_not_called()
        assert pane._md_browser.toPlainText().count('green') == 3
        e.document().find('One').insertText('Four')
        e.document().find('Three').insertText('**Five**')
        pane._md_live.stop()
        pane._refresh_live_preview()
        render.assert_called_once()
        assert 'Four' in pane._md_browser.toPlainText()
        assert 'Five' in pane._md_browser.toPlainText()


def test_search_opens_folded_code_after_refresh(pane):
    pane.md_btn.click()
    view = pane._md_browser
    first = next(iter(view.code_counts))
    view.set_fold(first, True)
    pane._render_md_preview()
    assert not view.document().findBlockByNumber(first).isVisible()
    pane._open_search()
    pane.search_bar.input.setText('pick')
    pane.search_bar._flush_pending()
    assert view.textCursor().selectedText() == 'pick'
    assert view.textCursor().block().isVisible()


def test_navigation_after_rename_and_removal(pane, tmp_path):
    from PyQt6.QtCore import QUrl
    original = tmp_path / 'orchard.md'
    renamed = tmp_path / 'garden.md'
    chapter = tmp_path / 'chapter.md'
    chapter.write_text('# Orchard')
    (tmp_path / 'end.md').write_text('# Fruit')
    pane.md_btn.click()
    pane._on_md_link_clicked(QUrl('chapter.md'))
    pane._on_md_link_clicked(QUrl('end.md'))
    original.rename(renamed)
    pane._apply_path_renamed(str(original), str(renamed))
    chapter.unlink()
    pane._apply_path_deleted(str(chapter))
    pane._nav_buttons[0].click()
    assert pane._current_file == str(renamed)


@pytest.mark.parametrize('source, index, line', [
    ('说明\n备注\n\n- [ ] 🍐\n- [ ] 🍎', 1, 4),
    ('说明\n采摘\n\n- [ ] 采摘\n- [ ] 采摘', 0, 3),
    ('- [ ] Pear\n  Apple\n- [ ] Apple\n- [ ] 🍊', 1, 2),
    ('```\n- [ ] Pear\n```\n\n- [ ] Pear\n- [ ] Pear', 1, 5),
])
def test_markers_are_structural(pane, source, index, line):
    from PyQt6.QtCore import QPoint
    pane.editor.setPlainText(source)
    pane.live_btn.click()
    QTest.qWait(70)
    view = pane._md_browser
    block = view.document().findBlockByNumber(view.tasks[index])
    point = view.cursorRect(QTextCursor(block)).center() - QPoint(12, 0)
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    lines = source.splitlines()
    lines[line] = lines[line].replace('[ ]', '[x]')
    assert pane.editor.toPlainText() == '\n'.join(lines)


@pytest.mark.parametrize('source, old', [
    ('🍐 ![Pear](fruit(1).png "Title")', 'fruit(1).png'),
    ('![Pear](<pear tree.png>)', 'pear tree.png'),
    ('![Pear][Tree]\n\n![Apple][tree]\n\n[tree]: old.png "Fruit"', 'old.png'),
])
def test_image_repair_destinations(pane, tmp_path, source, old):
    from PyQt6.QtCore import QUrl
    from PyQt6.QtGui import QImage
    target = tmp_path / 'new tree.png'
    img = QImage(20, 20, QImage.Format.Format_RGB32)
    img.fill(QColor('#558877'))
    assert img.save(str(target))
    pane.editor.setPlainText(source)
    pane.md_btn.click()
    with patch('file_editor.QFileDialog.getOpenFileName', return_value=(str(target), '')):
        pane._on_md_link_clicked(QUrl(next(iter(pane._missing_images))))
    assert pane.editor.toPlainText() == source.replace(old, 'new%20tree.png')
    assert not pane._missing_images
    pane.editor.undo()
    assert pane.editor.toPlainText() == source


def test_history_and_fold_follow_insertions(pane):
    from PyQt6.QtCore import QPoint, QUrl
    pane.editor.setPlainText('# Orchard\n\n```\npear\napple\n```\n\n' + 'Tree\n\n' * 30 +
                             '## Harvest\n\n' + 'Fruit\n\n' * 35)
    pane.md_btn.click()
    view = pane._md_browser
    view.set_fold(next(iter(view.code_counts)), True)
    pane._md_scroll_to_heading('harvest')
    pane._on_md_link_clicked(QUrl('#orchard'))
    pane._set_md_preview(False, False)
    QTextCursor(pane.editor.document()).insertText('Leaf\n\n' * 10)
    pane._set_md_preview(True, False)
    pane._navigate_md(False)
    assert view.cursorForPosition(QPoint(20, 23)).block().text() == 'Harvest'
    assert not view.document().findBlockByNumber(next(iter(view.code_counts))).isVisible()


def test_section_controls_search_and_table_header(pane):
    pane.editor.setPlainText('# Trees\n\n## Spring\n\nPear\n\n## Fall\n\nFruit\n\n'
                             '# Yield\n\n| Name | Count |\n|---|---|\n' + '| Pear | 3 |\n' * 80)
    pane.md_btn.click()
    QTest.qWait(100)
    view = pane._md_browser
    view.grab()
    assert view._section_buttons[0].isVisible()
    view._section_buttons[0].click()
    assert not view.document().find('Spring').block().isVisible()
    assert view.document().find('Yield').block().isVisible()
    view.fold_sections(True)
    assert view.verticalScrollBar().maximum() == 0
    assert view.hidden_tables
    view.reveal_match(view.document().find('Pear'))
    assert view.document().find('Pear').block().isVisible()
    assert not view.document().find('Fruit').block().isVisible()
    view.fold_sections(False)
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    view.grab()
    assert view.sticky_table == pane._md_tables[0][0]
    bar.setValue(0)
    view.grab()
    assert view.sticky_table is None


def test_hover_and_focus_layout(pane, tmp_path):
    from PyQt6.QtCore import QUrl
    (tmp_path / 'pear.md').write_text('# Trees\n\n## Pear Trees')
    assert 'Pear Trees' in pane._link_preview(QUrl('pear.md#pear-trees'))
    assert 'missing.md' in pane._link_preview(QUrl('missing.md'))
    assert pane._link_preview(QUrl('file:///other.md')) == ''
    with patch('app_config.get_config_path', return_value=tmp_path / 'settings.json'):
        pane.read_btn.click()
        pane._set_reading_style('width', 680)
        pane._set_reading_style('lines', 180)
        pane._set_reading_style('spacing', 90)
        assert pane._md_browser.maximumWidth() == 680
        assert pane._md_browser.document().find('Apples').blockFormat().lineHeight() > 0
        pane._focus_dialog.reject()


def test_gallery_navigation(pane, tmp_path, app):
    from PyQt6.QtGui import QImage
    from markdown_browser import MarkdownImageViewer
    for n in range(3):
        img = QImage(50 + n, 60, QImage.Format.Format_RGB32)
        img.fill(QColor('#448855'))
        assert img.save(str(tmp_path / f'{n}.png'))
    pane.editor.setPlainText('\n\n'.join(f'![Tree]({n}.png)' for n in range(3)))
    pane.md_btn.click()
    pane._view_md_image('1.png')
    viewer = pane.findChild(MarkdownImageViewer)
    app.setActiveWindow(viewer)
    viewer.canvas.setFocus()
    QTest.keyClick(viewer.canvas, Qt.Key.Key_Right)
    assert viewer.image.width() == 52
    QTest.keyClick(viewer.canvas, Qt.Key.Key_Left)
    assert viewer.image.width() == 51
    viewer.reject()


def test_restore_reading_from_disk(pane, tmp_path):
    from PyQt6.QtCore import QPoint
    path = tmp_path / 'guide.md'
    path.write_text('Pear\n\n' * 32 + '## Harvest\n\n' + 'Apple\n\n' * 35)
    settings = tmp_path / 'settings.json'
    with patch('app_config.get_config_path', return_value=settings), patch('file_editor._VIEW_STATE_REGISTRY', {}):
        pane.open_file(str(path))
        pane.md_btn.click()
        pane._md_scroll_to_heading('harvest')
        pane._close_editor()
        assert 'Harvest' not in settings.read_text() and str(path) not in settings.read_text()
        with patch('file_editor._VIEW_STATE_REGISTRY', {}):
            fresh = FileEditorWidget(THEMES['深蓝'])
            fresh.resize(660, 520)
            fresh.show()
            fresh.open_file(str(path))
            assert not fresh._in_md_preview
            fresh.md_btn.click()
            QTest.qWait(90)
            assert fresh._md_browser.cursorForPosition(QPoint(20, 23)).block().text() == 'Harvest'
            fresh._stop_watching()
            fresh.deleteLater()


def test_paste_website_over_selected_label(pane):
    from PyQt6.QtCore import QMimeData
    e = pane.editor
    mime = QMimeData()
    mime.setText('https://catalog.example.invalid/fruit(1)')
    source = '🍐 采摘[一]'
    e.setPlainText(source)
    e.setTextCursor(e.document().find('采摘[一]'))
    e.insertFromMimeData(mime)
    assert e.toPlainText() == r'🍐 [采摘\[一\]](https://catalog.example.invalid/fruit%281%29)'
    e.undo()
    assert e.toPlainText() == source
    e.setPlainText('```\nPear\n```')
    e.setTextCursor(e.document().find('Pear'))
    e.insertFromMimeData(mime)
    assert e.toPlainText() == '```\n' + mime.text() + '\n```'


def test_number_list_and_undo(pane):
    from PyQt6.QtWidgets import QMenu
    from i18n import t
    e = pane.editor
    original = '08) First\n    1. Nested\n08) Second\n01) Last'
    e.setPlainText(original)
    menu = QMenu(e)
    pane._source_actions(menu, e.document().find('Second'))
    next(a for a in menu.actions() if a.text() == t('editor.renumber')).trigger()
    assert e.toPlainText() == '08) First\n    1. Nested\n09) Second\n10) Last'
    e.undo()
    assert e.toPlainText() == original


@pytest.mark.parametrize('preview', [False, True])
def test_table_operations_and_undo(pane, preview):
    from PyQt6.QtWidgets import QMenu
    import markdown_source
    e = pane.editor
    original = '| Trees | Count |\n| --- | --- |\n| 梨 | 7 |\n| Apple | 4 |'
    e.setPlainText(original)
    if preview:
        pane.md_btn.click()
        QApplication.processEvents()
    for operation in range(6):
        menu = QMenu(pane)
        if preview:
            pane._table_actions(menu, pane._md_browser.document().find('7'))
        else:
            pane._source_actions(menu, e.document().find('7'))
        submenu = next(a.menu() for a in menu.actions() if a.menu())
        submenu.actions()[operation].trigger()
        rows = list(markdown_source.tables(e.toPlainText().splitlines()))[0][1]
        assert len(rows) == (5 if operation == 0 else 4)
        assert len(rows[0]) == (3 if operation == 1 else 2)
        assert rows[2][0] == '梨' and rows[2][1] == '7'
        if 2 <= operation <= 4:
            assert rows[1][1].startswith(':') == (operation != 4)
            assert rows[1][1].endswith(':') == (operation != 2)
        e.undo()
        assert e.toPlainText() == original
    assert markdown_source.cells(r'| a\|b | `x|y` |') == [r'a\|b', '`x|y`']


def test_move_whole_subtree_via_outline(pane):
    from PyQt6.QtWidgets import QMenu
    from i18n import t
    text = '# Trees\n\n## A\n\n### Fruit\n\nPear\n\n## B\n\nApple\n'
    pane.editor.setPlainText(text)
    pane.live_btn.click()
    pane.outline_btn.click()
    QTest.qWait(70)
    tree = pane.outline.tree
    item = pane.outline.items[1]
    def trigger(menu, pos):
        next(a for a in menu.actions() if a.text() == t('dirhistory.move_down')).trigger()
    with patch.object(QMenu, 'exec', trigger):
        pane._section_menu(tree.visualItemRect(item).center())
    assert pane.editor.toPlainText() == '# Trees\n\n## B\n\nApple\n\n## A\n\n### Fruit\n\nPear\n'
    pane.editor.undo()
    assert pane.editor.toPlainText() == text


def test_asset_review_protects_shared_and_rechecks(pane, tmp_path):
    from markdown_assets import AssetReview
    from message_box import MessageBox as QMessageBox
    folder = tmp_path / 'assets'
    folder.mkdir()
    for name in ['pear.png', 'apple tree.png', 'fruit.png', 'spare.png']:
        (folder / name).write_bytes(b'fixture')
    (tmp_path / 'other.md').write_text('![apple](assets/apple%20tree.png)')
    (folder / 'link.png').symlink_to(folder / 'pear.png')
    pane.editor.setPlainText('![pear](assets/pear.png)\n![missing](assets/lost.png)')
    pane._asset_review()
    dialog = pane.findChild(AssetReview)
    assert dialog.missing.item(0).text() == 'assets/lost.png'
    assert {p.name for p in dialog.files} == {'fruit.png', 'spare.png'}
    assert not dialog.trash.isEnabled()
    def choose(name):
        dialog.unused.item(list(dialog.files).index(folder / name)).setCheckState(Qt.CheckState.Checked)
    choose('fruit.png')
    (tmp_path / 'third.md').write_text('![fruit](assets/fruit.png)')
    with patch('markdown_assets.QFile.moveToTrash', return_value=(True, '')) as trash, patch.object(
            QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), patch.object(
            QMessageBox, 'warning') as warn:
        dialog.trash.click()
        trash.assert_not_called()
        warn.assert_called_once()
        choose('spare.png')
        dialog.trash.click()
        trash.assert_called_once_with(str(folder / 'spare.png'))
    dialog.reject()


def test_stale_task_click_cannot_change_identical_sibling(pane):
    e = pane.editor
    e.setPlainText('- [ ] Apple\n- [ ] Apple')
    pane.live_btn.click()
    cursor = QTextCursor(e.document())
    cursor.movePosition(QTextCursor.MoveOperation.NextBlock, QTextCursor.MoveMode.KeepAnchor)
    cursor.removeSelectedText()
    assert pane._md_live.isActive()
    pane._toggle_md_task(0)
    assert e.toPlainText() == '- [ ] Apple'


def test_asset_literal_percent_and_unicode_equivalence(pane, tmp_path):
    import markdown_assets
    folder = tmp_path / 'assets'
    folder.mkdir()
    for name in ('pear%20tree.png', 'pear tree.png', 'cafe\u0301.png', 'extra.png'):
        (folder / name).write_bytes(b'fruit')
    source = '![pear](assets/pear%20tree.png)\n![coffee](assets/café.png)'
    assert pane._md_image_path('assets/pear%20tree.png') == str(folder / 'pear%20tree.png')
    _, unused = markdown_assets.review(pane._current_file, source, [], {'.png'})
    assert list(unused) == [folder / 'extra.png']


def test_indented_task_and_preview_heading_identity(pane):
    e, v = pane.editor, pane._md_browser
    e.setPlainText('    - [ ] sample\n\n- [ ] 梨\n- [ ] 梨\n\n# A\n## Tree\nPear\n# B\n## Tree\nApple')
    pane.md_btn.click()
    pane._toggle_md_task(v.tasks[-1])
    assert e.toPlainText().startswith('    - [ ] sample\n\n- [ ] 梨\n- [x] 梨')
    v.toggle_section(v.headings[1])
    pane.md_btn.click()
    QTextCursor(e.document()).insertText('Intro\n\n')
    pane.md_btn.click()
    assert not v.document().find('Pear').block().isVisible()
    assert v.document().find('Apple').block().isVisible()


@pytest.mark.parametrize('ref', ['[Tree][fruit]', '[Tree][]', '[Tree]'])
def test_paste_keeps_other_references(pane, ref):
    from PyQt6.QtCore import QMimeData
    e = pane.editor
    tail = ' and [Apple][fruit]\n\n[fruit]: old.md\n[Tree]: old.md'
    e.setPlainText('🍐 ' + ref + tail)
    e.setTextCursor(e.document().find('Tree'))
    mime = QMimeData()
    mime.setText('https://orchard.example.invalid')
    e.insertFromMimeData(mime)
    assert e.toPlainText() == '🍐 [Tree](' + mime.text() + ')' + tail
    e.undo()
    assert e.toPlainText() == '🍐 ' + ref + tail


def test_check_local_targets_and_jump(pane, tmp_path):
    from PyQt6.QtWidgets import QListWidget
    (tmp_path / 'fruit list.md').write_text('# **Pear**\n# Pear', encoding='utf8')
    source = ('# 春季\n[季节](#春季) [梨](fruit%20list.md#pear-1) [web](https://example.invalid)\n'
              '[Apple](lost.md)\n![Tree][tree]\n[Pear](fruit%20list.md#missing)\n'
              '[Pear](#autumn)\n\n[tree]: lost.png\n\n    [Skip](ignored.md)')
    pane.editor.setPlainText(source)
    assert [(n, name) for n, _, name in pane._link_issues()] == [
        (2, 'lost.md'), (3, 'lost.png'), (4, 'fruit%20list.md#missing'), (5, '#autumn')]
    pane.md_btn.click()
    pane._check_links()
    items = pane.findChild(QListWidget)
    for _ in range(100):
        if items.count() == 4:
            break
        QTest.qWait(20)
    assert items.count() == 4
    items.itemClicked.emit(items.item(1))
    assert not pane._in_md_preview and pane.editor.textCursor().blockNumber() == 3
    assert pane.editor.toPlainText() == source


def test_source_fold_edit_and_jump(pane):
    e = pane.editor
    e.setPlainText('# Trees\n## Pear\nFresh\n## Apple\nRipe')
    e.fold_source(1)
    assert not e.document().find('Fresh').block().isVisible()
    QTextCursor(e.document()).insertText('Intro\n\n')
    QTest.qWait(150)
    assert not e.document().find('Fresh').block().isVisible()
    assert e.document().find('Ripe').block().isVisible()
    e.fold_source()
    pane.goto_line(5)
    assert e.document().find('Fresh').block().isVisible()
    assert not e.document().find('Ripe').block().isVisible()
    e.fold_source(collapse=False)
    assert e.document().find('Ripe').block().isVisible()
    e.undo()
    assert e.toPlainText().startswith('# Trees')


def test_batch_list_menu(pane):
    from PyQt6.QtWidgets import QMenu
    from i18n import t
    e = pane.editor
    original = '- Pear\n- [ ] 🍏\n  - Green\n- [ ] Plum\n- Apple'
    e.setPlainText(original)
    c = e.document().find('🍏')
    c.setPosition(e.document().find('Plum').position(), QTextCursor.MoveMode.KeepAnchor)
    e.setTextCursor(c)
    def trigger(key):
        menu = QMenu(e)
        pane._source_actions(menu, e.textCursor())
        next(a for a in menu.actions() if a.text() == t(key)).trigger()
    trigger('editor.check_tasks')
    assert e.toPlainText() == original.replace('[ ]', '[x]')
    trigger('dirhistory.move_up')
    assert e.toPlainText().endswith('Plum\n- Pear\n- Apple')
    trigger('dirhistory.move_down')
    trigger('editor.uncheck_tasks')
    assert e.toPlainText() == original
    e.undo()
    assert e.toPlainText().count('[x]') == 2


def test_spreadsheet_paste_and_table_changes(pane):
    from PyQt6.QtCore import QMimeData
    from markdown_source import tables, format_table, cells
    e = pane.editor
    e.clear()
    mime = QMimeData()
    mime.setHtml('<table><tr><td>品种</td></tr></table>')
    mime.setText('品种\t数量\r\n"梨|树"\t3\r\n"青\n苹果"\t5\r\n')
    e.insertFromMimeData(mime)
    rows = next(tables(e.toPlainText().splitlines()))[1]
    assert rows[2:] == [[r'梨\|树', '3'], ['青 苹果', '5']]
    for key, row, col, expected in [('row_up', 3, 0, ['青 苹果', '5']),
                                    ('row_down', 2, 0, ['青 苹果', '5']),
                                    ('col_left', 2, 1, ['3', r'梨\|树']),
                                    ('col_right', 2, 0, ['3', r'梨\|树']),
                                    ('delete_col', 2, 0, ['3']),
                                    ('delete_row', 2, 0, ['青 苹果', '5'])]:
        assert cells(format_table(rows, key, row, col)[2]) == expected
    e.undo()
    assert e.toPlainText() == ''
    e.setPlainText('~~~\n\n~~~')
    pane.goto_line(2)
    e.insertFromMimeData(mime)
    assert '\t' in e.toPlainText()


def test_compact_header_and_selection_bounds(pane, app):
    pane.resize(350, 410)
    app.setActiveWindow(pane)
    e = pane.editor
    e.setFocus()
    e.setPlainText('梨Tree\nApple苹果\nHarvest')
    c = QTextCursor(e.document())
    c.setPosition(e.document().find('Apple').position(), QTextCursor.MoveMode.KeepAnchor)
    e.setTextCursor(c)
    QTest.qWait(300)
    assert pane.more_btn.isVisible() and pane.read_btn.isHidden()
    assert pane._format_bar.isVisible() and pane._format_bar.y() > e.cursorRect().bottom()
    QTest.keyClick(e, Qt.Key.Key_Escape)
    assert pane._format_bar.isHidden()
    pane.resize(540, 410)
    assert pane.read_btn.isVisible() and pane.more_btn.isHidden()


def test_mixed_text_and_quote_contrast(pane):
    e = pane.editor
    e.setPlainText('果园Orchard有12株。\n\n> 梨 [Tree](#tree) `count`')
    pane.md_btn.click()
    for theme in THEMES.values():
        pane.apply_theme(theme)
        doc = pane._md_browser.document()
        assert doc.begin().text() == '果园Orchard有12株。'
        assert doc.find('园').charFormat().fontLetterSpacing() > 0
        for word in ('梨', 'Tree', 'count'):
            c = doc.find(word)
            fmt = c.charFormat()
            bg = fmt.background() if word == 'count' else c.blockFormat().background()
            values = [_rel_luminance(*brush.color().getRgbF()[:3]) + .05 for brush in (bg, fmt.foreground())]
            assert max(values) / min(values) >= 4.5


def test_live_mixed_spacing_preserves_offsets(pane):
    e = pane.editor
    e.setPlainText('果园\n\nTree')
    pane.live_btn.click()
    e.document().find('Tree').insertText('梨Tree')
    pane._refresh_live_preview()
    doc = pane._md_browser.document()
    assert doc.find('梨').charFormat().fontLetterSpacing() > 0
    assert doc.toPlainText() == '果园\n梨Tree'


def test_move_item_body_numbers_and_code(pane):
    import markdown_editing as edit
    e = pane.editor
    source = '09) Pear\n10) Apple\n    Details\n    - Leaf\n11) Plum'
    e.setPlainText(source)
    changes = edit.list_changes(e, e.document().find('Pear'))
    edit.apply_list_change(e, changes['down'], e.document().revision())
    assert e.toPlainText() == '09) Apple\n    Details\n    - Leaf\n10) Pear\n11) Plum'
    e.undo()
    assert e.toPlainText() == source
    e.setPlainText('    - [ ] Pear\n    - [ ] Plum')
    assert not edit.list_changes(e, e.document().find('Pear'))


def test_task_context_does_not_reparse_preview(pane):
    import markdown_editing as edit
    e = pane.editor
    e.setPlainText('- [ ] Pear\n' * 1000)
    with patch.object(edit, 'task_lines', side_effect=AssertionError):
        c = e.document().find('Pear')
        assert 'check_tasks' in edit.list_changes(e, c)
        assert edit.source_index(e)[0] is edit.source_index(e)[0]
        e.document().find('[ ]').insertText('[x]')
        assert 'uncheck_tasks' in edit.list_changes(e, c)


def test_nested_link_and_undefined_reference(pane):
    pane.editor.setPlainText('- Tree\n    [Pear](gone.md)\n\n[Apple][fruit]\n![Plum][image]\n\n    [skip](other.md)')
    assert [line for line, _, _ in pane._link_issues()] == [1, 3, 4]


def test_cancel_link_scan(pane):
    from threading import Event
    from PyQt6.QtWidgets import QDialog
    started, stopped = Event(), Event()

    def scan(source, path, buffers, cancelled):
        started.set()
        for _ in range(100):
            if cancelled():
                stopped.set()
                break
            stopped.wait(.01)
        return []

    with patch.object(FileEditorWidget, '_scan_links', side_effect=scan):
        pane._check_links()
        assert started.wait(1)
        pane.findChild(QDialog).reject()
        assert stopped.wait(1)


def test_plain_tab_logs_and_explicit_table(pane):
    import markdown_editing as edit
    from PyQt6.QtCore import QMimeData
    e = pane.editor
    e.clear()
    mime = QMimeData()
    mime.setText('INFO\tstart\nWARN\tstop')
    e.insertFromMimeData(mime)
    assert e.toPlainText() == mime.text()
    e.undo()
    assert edit.paste_table(e, mime.text())
    assert '| INFO' in e.toPlainText()
    e.undo()
    edit.paste_plain(e, 'Tree\r\nLeaf')
    assert e.toPlainText() == 'Tree\nLeaf'


def test_table_keyboard_and_undo(pane):
    e = pane.editor
    source = '| Tree | Count |\n|---|---|\n| 🍐梨 | 3 |'
    e.setPlainText(source)
    e.setTextCursor(e.document().find('Count'))
    QTest.keyClick(e, Qt.Key.Key_Tab)
    assert e.textCursor().selectedText() == '🍐梨'
    QTest.keyClick(e, Qt.Key.Key_Backtab)
    assert e.textCursor().selectedText() == 'Count'
    e.setTextCursor(e.document().find('3'))
    QTest.keyClick(e, Qt.Key.Key_Tab)
    assert e.toPlainText().endswith('\n|   |   |')
    assert e.textCursor().positionInBlock() == 2
    e.undo()
    assert e.toPlainText() == source


def test_gutter_fold_edit_undo_and_switch(pane, tmp_path):
    from PyQt6.QtCore import QPoint
    e = pane.editor
    e.setPlainText('# Orchard\nPear\n# Grove\nApple')
    QTest.mouseClick(e._line_number_area, Qt.MouseButton.LeftButton, pos=QPoint(6, e.cursorRect().center().y()))
    assert not e.document().find('Pear').block().isVisible()
    e.document().find('Apple').insertText('Plum')
    e.undo()
    QTest.qWait(130)
    assert not e.document().find('Pear').block().isVisible()
    other = tmp_path / 'grove.md'
    other.write_text('# Grove\nLeaf')
    original = pane._current_file
    pane.open_file(str(other))
    assert e.document().find('Leaf').block().isVisible()
    pane.open_file(original)
    assert not e.document().find('Pear').block().isVisible()
    assert 'Apple' in e.toPlainText()


def test_progress_reveals_unfinished(pane):
    e, v = pane.editor, pane._md_browser
    e.setPlainText('# Fruit\n- [x] Apple\n- [ ] Pear\n- [ ] Plum')
    pane.md_btn.click()
    assert '1/3' in v.task_progress.text()
    v.fold_sections(True)
    v.task_progress.click()
    assert v.textCursor().block().text() == 'Pear'
    assert v.textCursor().block().isVisible()
    v.task_progress.click()
    assert v.textCursor().block().text() == 'Plum'


def test_link_suggestions(pane, tmp_path):
    e = pane.editor
    (tmp_path / 'fruit list.md').write_text('# Pear')
    for prefix, expected in [('#', '#pear'), ('fru', 'fruit%20list.md')]:
        e.setPlainText('# Pear\n\n[Tree]()')
        c = e.document().find(')')
        c.setPosition(c.selectionStart())
        e.setTextCursor(c)
        QTest.keyClicks(e, prefix)
        assert e._link_popup and e._link_popup.isVisible()
        QTest.keyClick(e, Qt.Key.Key_Return)
        assert e.toPlainText().endswith('[Tree](' + expected + ')')


def test_wrapped_source_follows_inside_paragraph(pane):
    pane.resize(900, 410)
    e = pane.editor
    e.setPlainText('Orchard fruit ' * 800 + '\n\n# End')
    pane.live_btn.click()
    e.setLineWrapMode(e.LineWrapMode.WidgetWidth)
    _settle(pane)
    bar = e.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    _settle(pane)
    assert e.firstVisibleBlock().blockNumber() == 0
    preview = pane._md_browser.verticalScrollBar()
    assert .2 * preview.maximum() < preview.value() < .8 * preview.maximum()


def test_hidden_images_reloaded_on_unfold(pane, tmp_path):
    from PyQt6.QtGui import QImage
    image = QImage(20, 30, QImage.Format.Format_RGB32)
    image.fill(QColor('green'))
    assert image.save(str(tmp_path / 'tree.png'))
    pane.editor.setPlainText('# Orchard\n\n![Tree](tree.png)')
    pane.md_btn.click()
    _settle(pane)
    assert pane._loaded_images
    pane._md_browser.fold_sections(True)
    _settle(pane)
    assert not pane._loaded_images
    pane._md_browser.fold_sections(False)
    _settle(pane)
    assert pane._loaded_images


def test_large_grid_keeps_cells_scrollable_and_sticky(pane):
    columns = 64
    source = ('| Fruit ' * columns + '|\n' + '| --- ' * columns + '|\n'
              + ('| Pear ' * columns + '|\n') * 64)
    pane.editor.setPlainText(source)
    pane.md_btn.click()
    view = pane._md_browser
    table = view.tables[0][0]
    assert not table.format().borderCollapse()
    assert table.columns() == columns and table.rows() == 65
    view.verticalScrollBar().setValue(200)
    bar = view.horizontalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum())
    view.grab()
    assert view.sticky_table == table
    assert pane._cell_text(table.cellAt(64, 63)) == 'Pear'


@pytest.mark.parametrize('body', ['\n\n  Apple notes', '\nApple notes', '\n  - Leaf\n\n  Apple notes'])
def test_move_list_paragraph_and_back(pane, body):
    import markdown_editing as edit
    e = pane.editor
    source = '- Pear\n- Apple' + body + '\n- Plum'
    e.setPlainText(source)
    for op in ['down', 'up']:
        change = edit.list_changes(e, e.document().find('Pear'))[op]
        edit.apply_list_change(e, change, e.document().revision())
        if op == 'down':
            assert e.toPlainText() == '- Apple' + body + '\n- Pear\n- Plum'
    assert e.toPlainText() == source


def test_completion_replaces_path_preserving_fragment_and_title(pane, tmp_path):
    (tmp_path / 'fruit list.md').write_text('# Pear')
    e = pane.editor
    for raw, typed, result in [('old.md#pear', 'fru', 'fruit%20list.md#pear'), ('#old', '#', '#pear')]:
        e.setPlainText('# [Pear](fruit.md)\n\n🍐 [Go](' + raw + ' "Fruit")')
        c = e.document().find('[Go](')
        c.clearSelection()
        e.setTextCursor(c)
        QTest.keyClicks(e, typed)
        QTest.keyClick(e, Qt.Key.Key_Return)
        assert e.toPlainText().endswith('[Go](' + result + ' "Fruit")')


def test_nested_link_check(pane):
    pane.editor.setPlainText('[![Tree](missing.png)](lost.md)\n[![Seed][photo]][guide]\n\n'
                             '[photo]: leaf.png\n[guide]: fruit.md')
    assert [name for _, _, name in pane._link_issues()] == ['missing.png', 'lost.md', 'leaf.png', 'fruit.md']


@pytest.mark.parametrize('preview', [False, True])
def test_drag_outline_preserves_subtree(pane, preview):
    from PyQt6.QtCore import QPoint
    e = pane.editor
    original = '# Trees\n## Pear\n### Green\nNotes\n## Apple\n## Plum\n'
    e.setPlainText(original)
    pane.resize(960, 540)
    if preview:
        pane.live_btn.click()
    pane.outline_btn.click()
    QTest.qWait(100)
    tree = pane.outline.tree
    a = tree.visualItemRect(pane.outline.items[1]).center()
    b = tree.visualItemRect(pane.outline.items[-1]).center() + QPoint(0, 4)
    QTest.mousePress(tree.viewport(), Qt.MouseButton.LeftButton, pos=a)
    QTest.mouseMove(tree.viewport(), b)
    QTest.mouseRelease(tree.viewport(), Qt.MouseButton.LeftButton, pos=b)
    moved = '# Trees\n## Apple\n## Plum\n## Pear\n### Green\nNotes\n'
    assert e.toPlainText() == moved
    e.undo()
    assert e.toPlainText() == original
    e.redo()
    assert e.toPlainText() == moved


def test_literal_table_text(pane):
    import markdown_editing as edit
    e = pane.editor
    e.clear()
    assert edit.paste_table(e, 'Fruit\tNote\nPear\t**ripe** | fruit', literal=True)
    pane.md_btn.click()
    assert '**ripe** | fruit' in pane._md_browser.toPlainText()
    e.undo()
    assert e.toPlainText() == ''


def test_source_state_across_windows(pane, tmp_path):
    path = tmp_path / 'harvest.md'
    path.write_text('# Pear\nNotes\n# Apple\n' + 'Plum\n' * 130)
    with patch('app_config.get_config_path', return_value=tmp_path / 'settings.json'):
        pane.open_file(str(path))
        pane.editor.fold_source(0)
        pane.goto_line(95)
        pane.editor.verticalScrollBar().setValue(65)
        pane._save_view_state()
        with patch('file_editor._VIEW_STATE_REGISTRY', {}):
            fresh = FileEditorWidget(THEMES['浅色'])
            fresh.resize(480, 530)
            fresh.show()
            try:
                fresh.open_file(str(path))
                QTest.qWait(50)
                assert fresh.editor.textCursor().blockNumber() == 94
                assert fresh.editor.verticalScrollBar().value() == 65
                assert not fresh.editor.document().find('Notes').block().isVisible()
                fresh.editor.insertPlainText('Mixed')
                assert 'Mixed' not in pane.editor.toPlainText()
                fresh.editor.undo()
                assert fresh.editor.toPlainText() == pane.editor.toPlainText()
            finally:
                fresh._stop_watching()
                fresh.deleteLater()


def test_ime_hides_completion_and_commits_once(pane, app):
    from PyQt6.QtGui import QInputMethodEvent
    e = pane.editor
    app.setActiveWindow(pane)
    e.setFocus()
    e.setPlainText('# 梨树\n\n[详情]()')
    c = e.document().find(')')
    c.setPosition(c.selectionStart())
    e.setTextCursor(c)
    QTest.keyClicks(e, '#')
    assert e._link_popup.isVisible()
    app.sendEvent(e, QInputMethodEvent('li', []))
    assert e._ime_composing and not e._link_popup.isVisible()
    event = QInputMethodEvent()
    event.setCommitString('梨')
    app.sendEvent(e, event)
    assert not e._ime_composing and e.toPlainText().endswith('(#梨)')
    assert e._link_popup.isVisible()
    QTest.keyClick(e, Qt.Key.Key_Return)
    assert e.toPlainText().endswith('(#梨树)')


@pytest.mark.parametrize('source', ['![Tree](tree.png "Note")', '![Tree][ref]\n\n[ref]: tree.png',
                                    '🍐 <img src="tree.png">'])
def test_width_menu_round_trip(pane, tmp_path, source):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QImage
    from PyQt6.QtWidgets import QInputDialog, QMenu
    image = QImage(240, 100, QImage.Format.Format_RGB32)
    image.fill(QColor('green'))
    path = tmp_path / 'tree.png'
    assert image.save(str(path))
    before = path.read_bytes()
    pane.editor.setPlainText(source)
    pane.md_btn.click()
    v = pane._md_browser
    for index in (0, 1):
        QTest.qWait(50)
        c = v.document().find('\ufffc')
        c.setPosition(c.selectionStart())
        pos = v.cursorRect(c).center() + QPoint(7, 0)
        menu = QMenu(pane)
        pane._image_width_actions(menu, pos, 'tree.png')
        with patch.object(QInputDialog, 'getInt', return_value=(90, True)):
            menu.actions()[index].trigger()
        if index == 0:
            assert 'width=' in pane.editor.toPlainText()
            assert '{width=' not in v.toPlainText()
    assert pane.editor.toPlainText() == source and path.read_bytes() == before
    pane.editor.undo()
    assert 'width=' in pane.editor.toPlainText()


def test_export_expands_hidden_content_and_embeds_images(pane, tmp_path):
    from PyQt6.QtGui import QImage
    import markdown_export
    image = QImage(80, 50, QImage.Format.Format_RGB32)
    image.fill(QColor('green'))
    assert image.save(str(tmp_path / 'tree.png'))
    source = '# 果园\n\n![Tree](tree.png)\n\n~~~python\ndef harvest():\n    return 42\n~~~\n\n[bad](javascript:alert)'
    pane.editor.setPlainText(source)
    pane.md_btn.click()
    pane._md_browser.fold_sections(True)
    html = markdown_export.render(pane, False).decode()
    assert 'data:image/png;base64,' in html and 'harvest' in html and '果园' in html
    assert 'javascript:' not in html
    assert markdown_export.render(pane, True).startswith(b'%PDF-')
    assert pane._md_browser.collapsed and pane.editor.toPlainText() == source
    with pytest.raises(ValueError):
        markdown_export.save(pane, pane._current_file, False)


def _export_pdf(pane, path, options=None):
    from markdown_export import PageOptions
    from markdown_export_ui import start_export
    from PyQt6.QtTest import QSignalSpy
    from message_box import MessageBox as QMessageBox
    with patch.object(QMessageBox, 'warning') as warning:
        dialog = start_export(pane, pane, path, True, options or PageOptions())
        warning.assert_not_called()
        finished = QSignalSpy(dialog.process.finished)
        # Give the native process and pipe notifiers a running event loop,
        # including on Windows when the parent uses the offscreen plugin.
        if not finished.wait(40000):
            warning.assert_not_called()
            detail = f'{dialog.process.state()}, progress={dialog.value()}'
            dialog.cancel_render()
            pytest.fail(f'PDF export timeout: {detail}')
        warning.assert_not_called()
        assert finished[0][0] == 0
        assert path.is_file()


def _page_text(pdf, number):
    page = pdf[number]
    try:
        text = page.get_textpage()
        try:
            return text.get_text_range()
        finally:
            text.close()
    finally:
        page.close()


def _render_page(pdf, number, size):
    from markdown_export_ui import render_page
    return render_page(pdf, number, size)


def test_export_grid_rendered_pages(pane, tmp_path):
    from PyQt6.QtCore import QSize
    from pypdfium2 import PdfDocument
    import markdown_export as export

    def render(name, options):
        path = tmp_path / name
        _export_pdf(pane, path, options)
        return PdfDocument(path.read_bytes())

    pane.editor.setPlainText('| Variety | ' + ' | '.join(f'W{i:02}' for i in range(1, 24))
                             + ' |\n' + '| --- ' * 24 + '|\n'
                             + ''.join(f'| P{n:02} | ' + ' | '.join(f'{n:02}{i:02}' for i in range(1, 24))
                                       + ' |\n' for n in range(40)))
    pdf = render('grid.pdf', export.PageOptions())
    width, height = pdf.get_page_size(0)
    assert width > height
    assert len(pdf) > 2
    pages = [''.join(_page_text(pdf, i).split()) for i in range(len(pdf))]
    for i, page in enumerate(pages):
        assert 'Variety' in page and f'{i + 1}/{len(pages)}' in page
    assert all(f'{n:02}{i:02}' in ''.join(pages) for i in range(1, 24) for n in range(40))

    pane.editor.setPlainText('# Orchard\n\nPears')
    pdf = render('portrait.pdf', export.PageOptions('portrait', 16, 25, False))
    assert '1/1' not in ''.join(_page_text(pdf, 0).split())
    assert pdf.get_page_size(0)[0] < pdf.get_page_size(0)[1]
    image = _render_page(pdf, 0, QSize(300, 424))
    assert not image.isNull()
    ink = [(x, y) for x in range(300) for y in range(424)
           if image.pixelColor(x, y).alpha() > 32 and image.pixelColor(x, y).lightness() < 200]
    assert ink and all(31 <= x <= 269 and 31 <= y <= 393 for x, y in ink)


def test_rebased_html_and_completion(pane, tmp_path):
    import markdown_export

    (tmp_path / 'pear.md').write_text('# Fruit', encoding='utf8')
    e = pane.editor
    e.setPlainText('[Go](old(1).md#fruit "Tree")')
    cur = e.document().find('[Go](')
    cur.clearSelection()
    e.setTextCursor(cur)
    QTest.keyClicks(e, 'pe')
    QTest.keyClick(e, Qt.Key.Key_Return)
    assert e.toPlainText() == '[Go](pear.md#fruit "Tree")'
    folder = tmp_path / 'exports'
    folder.mkdir()
    path = folder / 'tree.html'
    markdown_export.save(pane, path, False)
    assert 'href="../pear.md#fruit"' in path.read_text(encoding='utf8')


def test_editor_status_and_reader_toolbar(pane):
    from editor_status import statistics
    from PyQt6.QtCore import QEvent, QPointF
    from PyQt6.QtGui import QMouseEvent

    assert statistics('果树 Pear tree', False) == (2, 2, 10, 1, 0, 0)
    assert statistics('- [x] A\n- [ ] B\n~~~\n- [x] C\n~~~', True)[-2:] == (1, 2)
    pane.status.index()
    with patch('editor_status.QInputDialog.getInt', return_value=(5, True)):
        pane.status.position.click()
    assert pane.status.position.text() == '5 : 1'
    assert pane.status.chapter.toolTip() == 'Harvest'
    pane.read_btn.click()
    toolbar = pane._reader_toolbar
    toolbar.set_auto(True)
    pane._md_browser.setFocus()
    with patch.object(toolbar, 'underMouse', return_value=False):
        toolbar.collapse()
    assert toolbar.isHidden()
    QApplication.sendEvent(pane._md_browser.viewport(), QMouseEvent(
        QEvent.Type.MouseMove, QPointF(25, 4), QPointF(25, 4),
        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    assert toolbar.isVisible()
    pane._focus_dialog.reject()
    assert not toolbar.timer.isActive()


def test_reopen_and_live_edits(pane, tmp_path, app):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtGui import QTextDocument
    import os

    e = pane.editor
    pane.live_btn.click()
    cur = e.document().find('Apples')
    e.setUndoRedoEnabled(False)
    for n in range(int(os.environ.get('STELLAR_TEST_MD_EDITS', 300))):
        cur.insertText(str(n % 7))
        cur.movePosition(QTextCursor.MoveOperation.Left, QTextCursor.MoveMode.KeepAnchor)
        if n % 30 == 0:
            pane._md_live.stop()
            pane._refresh_live_preview()
    e.setPlainText(pane._original_content)
    counts = []
    for _ in range(20):
        pane._close_editor()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert pane._md_browser.document().isEmpty()
        assert not pane._md_live.isActive() and not pane.status.timer.isActive()
        assert pane.open_file(str(tmp_path / 'orchard.md'))
        pane.live_btn.click()
        counts.append(len(pane.findChildren(QTextDocument)))
    assert len(set(counts[1:])) == 1


@pytest.mark.parametrize('pdf', [True, False])
def test_round27_export_job(pane, tmp_path, pdf):
    from PyQt6.QtCore import QTimer
    from message_box import MessageBox as QMessageBox
    from markdown_export_ui import start_export, preview_pdf
    from markdown_export import PageOptions

    target = tmp_path / ('tree.pdf' if pdf else 'tree.html')
    target.write_bytes(b'unchanged')
    with patch.object(QMessageBox, 'warning') as warning:
        progress = start_export(pane, pane, target, pdf, PageOptions())
        progress.close()
        QTest.qWait(120)
        assert target.read_bytes() == b'unchanged'
        from PyQt6.QtTest import QSignalSpy
        retry = start_export(pane, pane, target, pdf, PageOptions())
        finished = QSignalSpy(retry.process.finished)
        pane.editor.setPlainText('Newer')
        if not finished.wait(40000):
            retry.cancel_render()
            pytest.fail('Export retry did not finish')
        warning.assert_not_called()
        assert finished[0][0] == 0
    data = target.read_bytes()
    if pdf:
        assert data.startswith(b'%PDF')
        QTimer.singleShot(80, lambda: QApplication.activeModalWidget().accept())
        assert preview_pdf(pane, data)
    else:
        assert b'Orchard' in data and b'Newer' not in data


def test_round27_mixed_and_index(pane, tmp_path):
    from message_box import MessageBox as QMessageBox
    from editor_status import statistics
    assert statistics('读完了。\n~~~\n' + 'print("pear")\n'*500 + '~~~', True)[3] == 1
    path = tmp_path / 'mixed.md'
    path.write_bytes(b'# Orchard\r\n\nPear\r\n')
    pane.open_file(str(path))
    pane.status.index()
    with patch.object(pane.status, 'index', side_effect=AssertionError):
        pane.editor.insertPlainText('# New ')
        assert pane.status.headings[0][2].startswith('New')
    with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as confirm:
        assert not pane.save_file(silent=True)
        confirm.assert_not_called()
        assert not pane.save_file()
        assert path.read_bytes() == b'# Orchard\r\n\nPear\r\n'
        confirm.return_value = QMessageBox.StandardButton.Yes
        assert pane.save_file()
        assert path.read_bytes().count(b'\r\n') == 3



def test_round28_drag_and_select(pane, tmp_path):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QImage
    image = QImage(240, 100, QImage.Format.Format_RGB32)
    image.fill(QColor('green'))
    path = tmp_path / 'orchard.png'
    assert image.save(str(path))
    e = pane.editor
    source = 'Pear 梨🍐\n\nPear\n\n![Tree](orchard.png)'
    e.setPlainText(source)
    e.set_paragraph_focus(True)
    e.setTextCursor(e.document().find('Pear'))
    assert 'W 1' in pane.status.position.text()
    with patch.object(e, '_paint_occurrences', wraps=e._paint_occurrences) as paint:
        e.grab()
        assert paint.called
    e.set_paragraph_focus(False)
    pane.md_btn.click()
    v = pane._md_browser
    QTest.qWait(70)
    c = v.document().find('\ufffc')
    c.setPosition(c.selectionStart())
    pos = v.cursorRect(c).center() + QPoint(235, 0)
    assert v._image_edge(pos)
    QTest.mousePress(v.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    QTest.mouseMove(v.viewport(), pos - QPoint(80, 0))
    QTest.mouseRelease(v.viewport(), Qt.MouseButton.LeftButton, pos=pos - QPoint(80, 0))
    assert '{width=160px}' in e.toPlainText()
    e.undo()
    assert e.toPlainText() == source


def test_round29_palette_progress_and_numbers(pane):
    from PyQt6.QtWidgets import QMenu
    v = pane._md_browser
    source = '# Orchard\n\n## Pear\n\n~~~python\n' + 'pear = 3\n'*80 + '~~~'
    pane.editor.setPlainText(source)
    original = pane.editor.styleSheet()
    with patch('app_config.update_config'):
        pane.read_btn.click()
        menu = QMenu(v)
        pane._numbers_action(menu)
        menu.actions()[0].trigger()
        assert v.code_numbers
        for name in ('paper', 'soft_dark'):
            pane._set_reader_palette(name)
            QTest.qWait(60)
            assert v.palette().base().color() == QColor(pane._reader_theme()['terminal_bg'])
            v.verticalScrollBar().setValue(v.verticalScrollBar().maximum() // 2)
            v.grab()
            assert 'Orchard › Pear' in v.progress.toolTip()
            assert abs(v.track.width() - v.width()/2) < 2
            assert v.code_counts[v.code_starts[0]] == 80
        pane._focus_dialog.reject()
        assert pane.editor.styleSheet() == original
        assert pane.editor.toPlainText() == source
        assert pane._reader_theme() is pane.theme


def test_round30_heading_cache_and_unicode(pane, tmp_path):
    from markdown_source import source_headings
    from PyQt6.QtGui import QInputMethodEvent
    e = pane.editor
    pane.resize(355, 380)
    pane.set_editor_point_size(21)
    e.setPlainText('# Pear\n\n## Garden\n\nFruit')
    pane.status.index()
    e.moveCursor(QTextCursor.MoveOperation.End)
    event = QInputMethodEvent()
    event.setCommitString('梨🍐')
    QApplication.sendEvent(e, event)
    assert e.toPlainText().endswith('梨🍐')
    assert not pane.status.timer.isActive()
    assert pane.status.position.text() == '5 : 8'
    e.undo()
    e.redo()
    assert e.toPlainText().endswith('梨🍐')
    pane.goto_line(3)
    e.insertPlainText('~~~')
    assert pane.status.timer.isActive()
    from PyQt6.QtTest import QSignalSpy
    assert QSignalSpy(pane.status.timer.timeout).wait(2000)
    assert pane.status.headings == list(source_headings(e.toPlainText().split('\n')))
    path = tmp_path / 'rain.md'
    path.write_text('# Rain', encoding='utf8')
    assert pane.open_file(str(path))
    assert pane.open_file(str(tmp_path / 'orchard.md'))
    e.undo()
    assert '## Garden' in e.toPlainText()
    assert pane._autosave_tick()
    assert pane.status.stats.geometry().right() <= pane.status.width()


def test_round30_incremental_budget(pane):
    """Benchmark ordinary edits separately from the initial heading scan."""
    from time import perf_counter
    e = pane.editor
    e.setPlainText('## Orchard\n\nPear tree grows.\n\n' * 1800)
    start = perf_counter()
    pane.status.index()
    scan = perf_counter() - start
    e.moveCursor(QTextCursor.MoveOperation.End)
    start = perf_counter()
    import markdown_source
    with patch('markdown_source.prose', wraps=markdown_source.prose) as parse:
        for _ in range(32):
            e.insertPlainText('果')
        assert parse.called and all(len(call.args[0]) == 1 for call in parse.call_args_list)
    elapsed = perf_counter() - start
    assert not pane.status.timer.isActive()
    assert len(pane.status.headings) == 1800
    print(f'Heading scan {scan*1000:.1f} ms, 32 edits {elapsed*1000:.1f} ms')


def test_export_target_changed_while_rendering(pane, tmp_path):
    from message_box import MessageBox as QMessageBox
    from markdown_export_ui import start_export
    from markdown_export import PageOptions

    path = tmp_path / 'notes.html'
    with patch.object(QMessageBox, 'warning') as warning:
        start_export(pane, pane, path, False, PageOptions())
        path.write_bytes(b'new file')
        for _ in range(200):
            QTest.qWait(15)
            if warning.called:
                break
        warning.assert_called_once()
        assert path.read_bytes() == b'new file'


@pytest.mark.parametrize('rename', [False, True])
def test_retarget_editor_mode_without_reopening(pane, tmp_path, rename):
    from PyQt6.QtWidgets import QFileDialog
    from editor_highlighting import MarkdownHighlighter
    source = tmp_path / 'orchard.md'
    pane.editor.insertPlainText('🍐')
    pane.live_btn.click()
    for name in ('tree.txt', 'tree.html', 'tree.markdown'):
        target = tmp_path / name
        if rename:
            source.rename(target)
            pane._apply_path_renamed(str(source), str(target))
        else:
            with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(target), '')):
                assert pane.save_file_as()
        assert pane._md_preview_supported == (name == 'tree.markdown')
        assert pane._html_preview_supported == (name == 'tree.html')
        assert isinstance(pane._highlighter, MarkdownHighlighter) == pane._md_preview_supported
        assert not pane._md_split and pane._stack.currentIndex() == 0
        assert pane.editor.toPlainText().startswith('🍐')
        source = target
    pane.editor.undo()
    assert pane.editor.toPlainText().startswith('# Orchard')


def test_refresh_heading_breadcrumb_after_live_edit(pane):
    pane.editor.setPlainText('# Orchard\n\n## Fruit\n\n' + 'Pears\n\n' * 80)
    pane.live_btn.click()
    v = pane._md_browser
    pane.editor.document().find('Orchard').insertText('Garden')
    pane._refresh_live_preview()
    assert v.paths[v.headings[-1]] == 'Garden › Fruit'
    pane.editor.undo()
    pane._refresh_live_preview()
    assert v.paths[v.headings[-1]] == 'Orchard › Fruit'


def test_copied_markdown_rebases_preview(pane, tmp_path):
    from PyQt6.QtWidgets import QFileDialog
    from PyQt6.QtCore import QUrl
    folder = tmp_path / 'other'
    folder.mkdir()
    target = folder / 'guide.md'
    pane.md_btn.click()
    with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(target), '')):
        assert pane.save_file_as()
    assert pane._in_md_preview
    base = pane._md_browser.document().baseUrl()
    assert Path(base.resolved(QUrl('pear.md')).toLocalFile()) == folder / 'pear.md'


def test_reading_metrics_link_labels_and_code(pane):
    from editor_status import statistics
    e = pane.editor
    e.setPlainText("pear-tree don't 梨 𠀀")
    e.selectAll()
    assert 'W 4' in pane.status.position.text()
    assert statistics('[Pear](guide(week(1)).md)\n' * 200, True)[3] == 1
    assert statistics('## [Pear](guide.md "Long title")\n' * 200, True)[3] == 1


def test_oversized_cell_image_stays_within_column(pane, tmp_path):
    from PyQt6.QtCore import QSize
    from PyQt6.QtGui import QImage
    from pypdfium2 import PdfDocument

    image = QImage(1300, 700, QImage.Format.Format_RGB32)
    image.fill(QColor('#69996f'))
    assert image.save(str(tmp_path / 'pear.png'))
    pane.editor.setPlainText('| Tree | Notes | Boxes | Last |\n|---|---|---|---|\n'
                             '| Pear | ![fruit](pear.png) | Box94 | Tail94 |\n')
    pane.md_btn.click()
    view = pane._md_browser
    QTest.qWait(80)
    marker = view.document().find('\ufffc')
    assert 0 < marker.charFormat().toImageFormat().width() <= view.viewport().width() / 4
    path = tmp_path / 'orchard.pdf'
    _export_pdf(pane, path)
    pdf = PdfDocument(path.read_bytes())
    assert 'Tail94' in _page_text(pdf, 0)
    bitmap = _render_page(pdf, 0, QSize(354, 500))
    green = [x for x in range(bitmap.width()) for y in range(0, 240, 3)
             if bitmap.pixelColor(x, y).green() - bitmap.pixelColor(x, y).red() > 30]
    assert green and max(green) - min(green) < bitmap.width() // 4


def test_source_index_matches_full_parse_through_edits(pane):
    from markdown_source import source_headings
    import random
    rnd = random.Random(35)
    e = pane.editor
    e.setPlainText('# Orchard\n\nPears\n====\n\n## Tree\n\n~~~\n## Code\n~~~\n')
    pane.status.index()
    for _ in range(150):
        line = rnd.randrange(e.blockCount())
        cursor = QTextCursor(e.document().findBlockByNumber(line))
        cursor.select(QTextCursor.SelectionType.LineUnderCursor)
        cursor.insertText(rnd.choice(['## Pear', '梨🍐', '---', '==', '~~~', 'fruit', '', '# Apple']))
        if pane.status.timer.isActive():
            pane.status.index()
        assert pane.status.headings == list(source_headings(e.toPlainText().split('\n')))


def test_pdf_emoji_clusters_are_visible_and_html_remains_text(pane, tmp_path):
    import sys
    from PyQt6.QtCore import QSize
    from PyQt6.QtGui import QTextDocument
    from pypdfium2 import PdfDocument
    import markdown_export

    text = '梨🍐👩🏽‍💻🇬🇧3️⃣ ✓ © 2026'
    doc = QTextDocument()
    doc.setPlainText(text)
    markdown_export._pdf_emoji(doc)
    assert doc.toPlainText() == '梨' + '\ufffc' * 4 + ' ✓ © 2026'
    pane.editor.setPlainText('# ' + text)
    html = markdown_export.render(pane, False).decode()
    assert '🍐👩🏽‍💻' in html
    path = tmp_path / 'fruit.pdf'
    _export_pdf(pane, path)
    pdf = PdfDocument(path.read_bytes())
    assert '2026' in _page_text(pdf, 0)
    if sys.platform == 'darwin':
        bitmap = _render_page(pdf, 0, QSize(596, 842))
        assert any(bitmap.pixelColor(x, y).saturation() > 110
                   for x in range(45, 270) for y in range(35, 160))
    assert pane.editor.toPlainText() == '# ' + text


@pytest.mark.parametrize('modifier', [
    Qt.KeyboardModifier.AltModifier,
    Qt.KeyboardModifier.ControlModifier,
    Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier,
])
@pytest.mark.parametrize('preview', [False, True])
def test_markdown_modified_link_click(pane, modifier, preview):
    url = 'https://books.invalid/a?vol=2&part=3#intro'
    pane.editor.setPlainText(f'🍐 [Guide]({url})。')
    pane._set_md_preview(preview)
    QApplication.processEvents()
    view = pane._md_browser if preview else pane.editor
    pos = view.cursorRect(view.document().find('Gu')).center()
    with patch('file_editor.QDesktopServices.openUrl') as opened:
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, modifier, pos)
        opened.assert_called_once()
        assert opened.call_args.args[0].toString() == url


def test_source_link_targets_and_edits(pane):
    pane._set_live_preview(True)
    editor = pane.editor
    editor.set_word_wrap(True)
    url = 'https://books.invalid/p(1)?x=2#n'
    editor.setPlainText(f'🍐 [目录][ref]\n\n[ref]: {url}\n\n({url})。注释\n\n[Go]({url})')
    QApplication.processEvents()
    with patch('file_editor.QDesktopServices.openUrl') as opened:
        for needle in ('目', '注', 'Go'):
            pos = editor.cursorRect(editor.document().find(needle)).center()
            assert editor.viewport().rect().contains(pos)
            QTest.mouseClick(editor.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.AltModifier, pos)
            assert opened.call_count == (2 if needle == 'Go' else 1)
        editor.setPlainText('[目录][ref]\n\n[ref]: https://new.invalid')
        pos = editor.cursorRect(editor.document().find('目')).center()
        QTest.mouseClick(editor.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.AltModifier, pos)
        assert [c.args[0].toString() for c in opened.call_args_list] == [url, url, 'https://new.invalid']


def test_source_plain_url_click_and_drag(pane):
    pane._set_md_preview(False)
    editor = pane.editor
    url = 'https://books.invalid/a(b)?q=2'
    text = f'🍐 ({url})。说明'
    editor.setPlainText(text)
    viewport = editor.viewport()
    pos = editor.cursorRect(editor.document().find('https')).center()
    end = editor.cursorRect(editor.document().find('books')).center()
    left, alt = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.AltModifier
    with patch('file_editor.QDesktopServices.openUrl') as opened:
        QTest.mouseClick(viewport, left, pos=pos)
        QTest.mousePress(viewport, left, alt, pos)
        QTest.mouseMove(viewport, end)
        QTest.mouseRelease(viewport, left, alt, end)
        assert editor.textCursor().hasSelection()
        opened.assert_not_called()
        QTest.mouseClick(viewport, left, alt, pos)
        opened.assert_called_once()
        assert opened.call_args.args[0].toString() == url
        assert editor.toPlainText() == text


def test_source_link_hover_and_local_targets(pane):
    from PyQt6.QtCore import QEvent, QPointF
    from PyQt6.QtGui import QMouseEvent

    pane._set_md_preview(False)
    editor = pane.editor
    editor.setPlainText('[Web](https://books.invalid)\n[Local](more.md)\n[App](custom://books)')
    viewport = editor.viewport()
    alt = Qt.KeyboardModifier.AltModifier
    with patch('file_editor.QDesktopServices.openUrl') as opened:
        for needle in ('We', 'Lo', 'Ap'):
            pos = editor.cursorRect(editor.document().find(needle)).center()
            move = QMouseEvent(QEvent.Type.MouseMove, QPointF(pos), Qt.MouseButton.NoButton,
                               Qt.MouseButton.NoButton, alt)
            QApplication.sendEvent(viewport, move)
            assert (viewport.cursor().shape() == Qt.CursorShape.PointingHandCursor) == (needle == 'We')
            if needle != 'We':
                QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, alt, pos)
        opened.assert_not_called()


def test_source_link_last_glyph_before_wrap(pane):
    from PyQt6.QtCore import QPointF

    pane._set_md_preview(False)
    editor = pane.editor
    editor.set_word_wrap(True)
    url = 'https://books.invalid/' + 'chapter/' * 16 + '?page=5'
    editor.setPlainText(f'[Read]({url})')
    QApplication.processEvents()
    block = editor.document().begin()
    layout = block.layout()
    assert layout.lineCount() > 1
    origin = editor.blockBoundingGeometry(block).translated(editor.contentOffset()).topLeft()
    with patch('file_editor.QDesktopServices.openUrl') as opened:
        for n in range(layout.lineCount() - 1):
            line = layout.lineAt(n)
            end = line.textStart() + line.textLength()
            x = (line.cursorToX(end - 1)[0] + 3 * line.cursorToX(end)[0]) / 4
            pos = (origin + QPointF(x, line.y() + line.height() / 2)).toPoint()
            assert editor.viewport().rect().contains(pos)
            QTest.mouseClick(editor.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.AltModifier, pos)
            assert opened.call_count == n + 1
            assert opened.call_args.args[0].toString() == url


def test_preview_bare_url_before_prose(pane):
    url = 'https://books.invalid/a?vol=2#intro'
    pane.editor.setPlainText(f'🍐 {url}，详情。\n\n`https://code.invalid/a，示例`\n\n'
                             '[https://label.invalid](https://target.invalid/)')
    pane._set_md_preview(True)
    QApplication.processEvents()
    view = pane._md_browser

    def point(needle):
        return view.cursorRect(view.document().find(needle)).center()

    assert view.anchorAt(point('books')) == url
    assert not view.anchorAt(point('详'))
    assert not view.anchorAt(point('code'))
    assert view.anchorAt(point('label')) == 'https://target.invalid/'
    with patch('file_editor.QDesktopServices.openUrl') as opened:
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier,
                         point('books'))
        opened.assert_called_once()
        assert opened.call_args.args[0].toString() == url
