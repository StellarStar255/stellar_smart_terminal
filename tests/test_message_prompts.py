"""Exercise the real prompt widgets, including the Qt modal event loop."""
import math
import os
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QPlainTextEdit, QPushButton, QTextBrowser, QTextEdit, QToolButton
from i18n import get_language, set_language, SUPPORTED_LANGUAGES, t
from main_window_theme import message_box_qss
from message_box import MessageBox, notify
from themes import THEMES
import task_guard

B = MessageBox.StandardButton


@pytest.fixture(scope='session')
def prompt_application():
    # Keep one Qt runtime for all native dialogs and their deferred deletions.
    return QApplication.instance() or QApplication([])


@pytest.fixture
def app(prompt_application):
    previous = get_language()
    set_language('en')
    yield prompt_application
    prompt_application.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    set_language(previous)


def test_task_prompt_keeps_identity_and_escapes_markup(app):
    term = SimpleNamespace()
    term._owner_window = SimpleNamespace(
        tab_widget=SimpleNamespace(tabText=lambda i: 'Bloom (spring)-Meadow'),
        tab_cwds={0: '/garden/Meadow'}, tab_terminals={0: [term]},
        _find_tab_of_terminal=lambda x: 0, _custom_window_title='')
    with patch.object(task_guard, 'task_info', return_value=('bloom', 'status.running')):
        lines = task_guard.task_lines([term])
    assert lines == [('Meadow', 'Bloom (spring)', '', 'status.running')]
    assert '1 panes' not in task_guard.task_message(lines)
    box = MessageBox()
    box.setStandardButtons(B.Yes | B.Cancel)
    box.setStyleSheet(message_box_qss(THEMES['暗夜紫']))
    box.action('Close Tab', danger=True)
    box.setText(task_guard.task_message(lines))
    task_guard.show_details(box, lines + [('<b>Oak</b>', 'x' * 240, 'North', 'status.running')] * 8, THEMES['暗夜紫'])
    box.show()
    app.processEvents()
    view = box.findChild(QTextBrowser)
    assert '<b>Oak</b>' in view.toPlainText()
    assert view.verticalScrollBar().maximum() > 0
    assert view.horizontalScrollBar().maximum() == 0
    assert view.geometry().bottom() < box.button(B.Yes).mapTo(box, box.button(B.Yes).rect().topLeft()).y()
    assert box.defaultButton() is box.escapeButton() is box.button(B.Cancel)
    assert box.button(B.Yes).property('danger')
    box.close()


@pytest.mark.parametrize('theme', THEMES.values(), ids=THEMES.keys())
@pytest.mark.parametrize('key', [Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape])
@pytest.mark.parametrize('click_only', [False, True])
def test_close_prompt_focus_border_follows_keyboard(app, theme, key, click_only):
    box = MessageBox()
    box.setStandardButtons(B.Yes | B.Cancel)
    box.setStyleSheet(message_box_qss(theme))
    box.action('Close Tab', danger=True)
    # macOS can exclude push buttons from the tab chain.
    if click_only:
        for button in box.buttons():
            button.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
    lines = [('Garden', 'Watering', '', 'status.running')]
    box.setText(task_guard.task_message(lines))
    task_guard.show_details(box, lines, theme)
    box.show()
    # X11 delivers activation asynchronously after the window manager maps the dialog.
    assert QTest.qWaitForWindowActive(box, 3000)
    cancel, close = box.button(B.Cancel), box.button(B.Yes)

    def has_ring(button):
        image = button.grab().toImage()
        return image.pixelColor(image.width() // 2, 0).name() == theme['text']

    sizes = (cancel.size(), close.size())
    assert cancel.hasFocus() and has_ring(cancel) and not has_ring(close)
    direction = Qt.Key.Key_Right if close.x() > cancel.x() else Qt.Key.Key_Left
    QTest.keyClick(cancel, direction, Qt.KeyboardModifier.KeypadModifier)
    app.processEvents()
    assert close.hasFocus() and has_ring(close) and not has_ring(cancel)
    reverse = Qt.Key.Key_Left if direction == Qt.Key.Key_Right else Qt.Key.Key_Right
    QTest.keyClick(close, reverse, Qt.KeyboardModifier.KeypadModifier)
    assert cancel.hasFocus() and cancel.isDefault()
    QTest.keyClick(cancel, direction)
    assert close.hasFocus() and close.isDefault()
    assert (cancel.size(), close.size()) == sizes
    finished = QSignalSpy(box.finished)
    modifiers = Qt.KeyboardModifier.KeypadModifier if key == Qt.Key.Key_Enter else Qt.KeyboardModifier.NoModifier
    QTest.keyClick(close, key, modifiers)
    assert finished or finished.wait(1000)
    assert finished[0][0] == (B.Cancel if key == Qt.Key.Key_Escape else B.Yes)


@pytest.mark.parametrize('key', [Qt.Key.Key_Return, Qt.Key.Key_Escape])
def test_destructive_action_not_implicit(app, key):
    seen = []
    def press():
        dialog = app.activeModalWidget()
        seen.append((dialog.button(B.Yes).text(), dialog.button(B.No).text(), dialog.informativeText()))
        QTest.keyClick(dialog, key)
    QTimer.singleShot(0, press)
    result = MessageBox.question(None, 'Files', '<b>Peaches</b>', action='Delete', danger=True)
    assert result == B.No
    assert seen == [('Delete', 'Cancel', '<b>Peaches</b>')]


def test_draft_escape_preserves_backup(app):
    QTimer.singleShot(0, lambda: QTest.keyClick(app.activeModalWidget(), Qt.Key.Key_Escape))
    assert MessageBox.question(None, 'Draft', 'Orchard', B.Yes | B.No | B.Cancel, B.Yes,
                               action='Restore', negative='Delete Backup') == B.Cancel


@pytest.mark.parametrize('language', SUPPORTED_LANGUAGES)
@pytest.mark.parametrize('count,key', [(1, Qt.Key.Key_Return), (25, Qt.Key.Key_Escape)])
def test_trash_preview_and_safe_default(app, language, count, key):
    set_language(language)
    paths = [f'/Studio/Audio/Suite & Strings {i}' for i in range(count)]
    copied = []
    dialogs = []

    def show(dialog):
        dialogs.append(dialog)
        dialog.setStyleSheet(message_box_qss(THEMES['暗夜紫' if count == 1 else '浅色']))
        dialog.show()
        return B.No

    with patch.object(MessageBox, 'exec', show):
        MessageBox.question(None, t('explorer.confirm_delete_title'),
                            t('explorer.confirm_delete_many_msg', count=count),
                            B.Yes | B.No, B.No, action=t('notice.trash'), danger=True, paths=paths)
    box = dialogs[0]
    assert box.icon() == MessageBox.Icon.NoIcon
    app.processEvents()
    panel = box.findChild(QTextEdit)
    copy = box.findChild(QToolButton)
    assert panel.isVisible() and panel.isReadOnly()
    assert panel.toPlainText() == '\n'.join(paths)
    assert panel.horizontalScrollBar().maximum() == 0
    assert (panel.verticalScrollBar().maximum() > 0) == (count > 1), (
        panel.viewport().size(), panel.document().size(), panel.font().toString(), copy.size())
    if count == 1:
        # Even one path may wrap on a narrow screen with a long Copy label.
        content = math.ceil(panel.document().size().height())
        assert content <= panel.viewport().height()
        assert panel.height() <= max(copy.height(), 24, content + 4)
    assert not panel.geometry().intersects(copy.geometry())
    assert not any(b.text() == t('notice.details') for b in box.findChildren(QPushButton))
    assert box.defaultButton() == box.escapeButton() == box.button(B.No)
    assert box.button(B.Yes).property('danger')
    with patch.object(QApplication, 'clipboard', return_value=SimpleNamespace(setText=copied.append)):
        copy.click()
    assert copied == ['\n'.join(paths)] and box.isVisible()
    finished = QSignalSpy(box.finished)
    QTest.keyClick(box, key)
    assert len(finished) or finished.wait(1000)
    assert finished[0][0] == B.No


def test_details_copy_and_collapse(app):
    box = MessageBox()
    box.setWindowTitle('Import')
    box.setText('Unable to read file')
    box.setStandardButtons(B.Ok)
    text = 'A < B & C\n' * 200
    box.setDetailedText(text)
    box.show()
    app.processEvents()
    panel = box.findChild(QPlainTextEdit)
    buttons = {b.text(): b for b in box.findChildren(QPushButton)}
    assert panel.isHidden()
    buttons['Details'].click()
    app.processEvents()
    assert panel.isVisible() and panel.isReadOnly()
    assert panel.toPlainText() == text
    clipboard = SimpleNamespace(setText=lambda s: copied.append(s))
    copied = []
    with patch.object(QApplication, 'clipboard', return_value=clipboard):
        buttons['Copy'].click()
    assert copied == [text]
    assert box.isVisible()
    buttons['Details'].click()
    assert panel.isHidden()
    box.close()


def test_feedback_uses_status_bar(app):
    from unittest.mock import Mock
    parent = Mock()
    notify(parent, 'Saved')
    parent.window().statusbar.showMessage.assert_called_once_with('Saved', 4500)


@pytest.mark.parametrize('language', SUPPORTED_LANGUAGES)
def test_default_action_and_theme(app, language):
    set_language(language)
    for theme in THEMES.values():
        box = MessageBox()
        box.setStyleSheet(message_box_qss(theme))
        box.setWindowTitle(t('editor.autosave_restore_title'))
        box.setText(t('editor.autosave_restore_msg_stale', name='Forest', time='08:00', disk='09:00'))
        box.setStandardButtons(B.Yes | B.No | B.Cancel)
        box.action(t('notice.restore'))
        box.action(t('notice.delete_backup'), danger=True, button=B.No)
        box.show()
        app.processEvents()
        assert box.defaultButton() is box.button(B.Cancel)
        assert box.button(B.No).text() == t('notice.delete_backup')
        assert box.button(B.Cancel).text() == t('paste.btn_cancel')
        for button in box.buttons():
            assert button.width() >= button.minimumSizeHint().width()
            assert button.height() >= button.minimumSizeHint().height()
        box.close()


@pytest.mark.parametrize('language', SUPPORTED_LANGUAGES)
def test_update_actions_and_wrapped_warning(app, language):
    from PyQt6.QtWidgets import QLabel
    set_language(language)
    box = MessageBox()
    box.setStyleSheet(message_box_qss(THEMES['浅色']))
    box.setWindowTitle(t('update.title'))
    box.setIcon(box.Icon.Information)
    box.setText(t('update.available', latest='v2.3', current='2.2'))
    box.details_label = t('notice.release_notes')
    box.setDetailedText('New tools\n' * 240)
    box.addButton(t('update.download_install'), box.ButtonRole.AcceptRole)
    box.addButton(t('update.open_page'), box.ButtonRole.ActionRole)
    box.addButton(B.Cancel)
    box.show()
    app.processEvents()
    for button in box.buttons():
        assert button.width() >= button.minimumSizeHint().width()
    assert box.defaultButton() == box.button(B.Cancel)
    box.close()
    box = MessageBox()
    box.setStyleSheet(message_box_qss(THEMES['深蓝']))
    box.setWindowTitle(t('git.confirm_reset_title'))
    box.setText(t('git.confirm_reset_hard_msg', short='abcdeff'))
    box.setIcon(box.Icon.Question)
    box.setStandardButtons(B.Yes | B.No)
    box.action(t('toolbar_mgr.reset'), danger=True)
    box.show()
    app.processEvents()
    label = box.findChild(QLabel, 'qt_msgbox_informativelabel')
    assert label.height() >= label.heightForWidth(label.width())
    box.close()


def test_restart_checkbox_and_cancel(app):
    from PyQt6.QtWidgets import QCheckBox
    box = MessageBox()
    box.setIcon(box.Icon.Question)
    box.setText(t('update.restart_confirm'))
    box.setStandardButtons(B.Ok | B.Cancel)
    box.action(t('notice.restart'), button=B.Ok)
    box.setCheckBox(QCheckBox(t('update.reopen_windows')))
    box.show()
    app.processEvents()
    assert box.checkBox().isVisible()
    assert box.defaultButton() == box.button(B.Cancel)
    assert box.button(B.Ok).text() == t('notice.restart')
    box.close()


def test_update_retries_only_on_request(app):
    from main_window_update import UpdateMixin
    from PyQt6.QtWidgets import QWidget
    from unittest.mock import Mock

    class Window(QWidget, UpdateMixin):
        pass

    window = Window()
    window.statusbar = Mock()
    window._check_for_updates = Mock()
    QTimer.singleShot(0, lambda: QTest.keyClick(app.activeModalWidget(), Qt.Key.Key_Return))
    window._on_update_check_error('Timed out')
    window._check_for_updates.assert_not_called()
    QTimer.singleShot(0, lambda: app.activeModalWidget().findChild(QPushButton, 'primary').click())
    window._on_update_check_error('HTTP Error 403: rate limit exceeded')
    window._check_for_updates.assert_called_once()
    window.deleteLater()


def test_queued_translation_keeps_explicit_action(app):
    set_language('zh')
    box = MessageBox()
    box.setStandardButtons(B.Yes | B.No)
    box.action(t('tab.close'), danger=True)
    box.show()
    QApplication.sendEvent(box, QEvent(QEvent.Type.LanguageChange))
    app.processEvents()
    assert box.button(B.Yes).text() == t('tab.close')
    assert box.button(B.No).text() == t('paste.btn_cancel')
    box.close()


@pytest.mark.parametrize('language', SUPPORTED_LANGUAGES)
def test_task_status_colors_and_labels(app, language):
    from PyQt6.QtGui import QColor
    from themes import _rel_luminance, is_light

    def luminance(color):
        return _rel_luminance(*QColor(color).getRgbF()[:3])

    set_language(language)
    states = ['status.running', 'status.starting', 'tasks.pending', 'tasks.background', 'tasks.child']
    lines = [('Meadow', 'Bloom', '', key) for key in states]
    for theme in THEMES.values():
        box = MessageBox()
        box.setStyleSheet(message_box_qss(theme))
        box.setStandardButtons(B.Cancel)
        task_guard.show_details(box, lines, theme)
        box.show()
        app.processEvents()
        doc = box.findChild(QTextBrowser).document()
        cursor = doc.find('●')
        expected = (['#166534', '#92400e', '#0369a1', '#6b21a8', '#6b21a8'] if is_light(theme)
                    else ['#4ade80', '#fbbf24', '#38bdf8', '#c4b5fd', '#c4b5fd'])
        for key, color in zip(states, expected):
            assert not cursor.isNull()
            assert cursor.charFormat().foreground().color().name() == color
            label = doc.find(t(key), cursor)
            assert not label.isNull()
            assert label.charFormat().foreground().color().name() == color
            low, high = sorted([luminance(color), luminance(theme['bg_medium'])])
            assert (high + .05) / (low + .05) >= 4.5
            cursor = doc.find('●', label)
        assert cursor.isNull()
        box.close()


def test_long_heading_and_expanded_details_stay_on_screen(app):
    box = MessageBox()
    title = 'Endpoint ' + 'orchard' * 400
    box.setWindowTitle(title)
    box.setText('Connection failed')
    box.setDetailedText('Retry later\n' * 200)
    box.setIcon(box.Icon.Warning)
    box.setStyleSheet(message_box_qss(THEMES['浅色']))
    box.setStandardButtons(B.Retry | B.Cancel)
    box.show()
    app.processEvents()
    screen = box.screen().availableGeometry()
    assert box.width() <= screen.width()
    assert title in box.findChild(QTextBrowser).toPlainText()
    assert title not in box.windowTitle()
    toggle = next(b for b in box.findChildren(QPushButton) if b.isCheckable())
    panel = box.findChild(QPlainTextEdit)

    def wait_for_layout(opened):
        # X11 can still deliver the preceding move/resize after the click.
        # Wait for the native geometry to match the requested fixed size.
        from time import monotonic
        deadline = monotonic() + 3
        while monotonic() < deadline:
            QTest.qWait(10)
            if (panel.isVisible() == opened and box.size() == box.minimumSize()
                    and screen.contains(box.geometry())):
                return
        pytest.fail(f'Unsettled dialog: {box.geometry()}, expected {box.minimumSize()}, {screen}')

    frame = box.frameGeometry()
    frame.moveBottomRight(screen.adjusted(0, 0, -12, -12).bottomRight())
    box.move(frame.topLeft())
    QApplication.sync()
    wait_for_layout(False)
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
    wait_for_layout(True)
    assert box.geometry().bottom() <= screen.bottom()
    assert box.geometry().right() <= screen.right()
    expanded = box.size()
    for _ in range(3):
        toggle.click()
        wait_for_layout(False)
        toggle.click()
        wait_for_layout(True)
        assert box.size() == expanded
    assert box.defaultButton() == box.button(B.Cancel)
    box.close()


def test_task_names_preserve_spacing_and_markup(app):
    box = MessageBox()
    box.setStandardButtons(B.Cancel)
    lines = [('Blue  sky', 'A  <B> & C', 'North  1', 'status.running'),
             ('Blue sky', 'A <B> & C', 'North 1', 'tasks.pending')]
    task_guard.show_details(box, lines, THEMES['浅色'])
    box.show()
    app.processEvents()
    text = box.findChild(QTextBrowser).toPlainText()
    for line in lines:
        for value in line[:3]:
            assert value in text
    box.close()


@pytest.mark.parametrize('language', SUPPORTED_LANGUAGES)
@pytest.mark.parametrize('can_install', [True, False])
def test_update_dialog_layout(app, language, can_install):
    from update_dialog import UpdateDialog
    from PyQt6.QtWidgets import QWidget

    set_language(language)
    parent = QWidget()
    parent.current_theme = '暗夜紫' if can_install else '浅色'
    notes = '## Library\n\n- **Search** by title\n\n' * 50
    box = UpdateDialog(parent, '2.2', 'v2.3', notes, can_install)
    box.show()
    app.processEvents()
    view = box.findChild(QTextBrowser)
    assert view.isVisible() and view.verticalScrollBar().maximum() > 0
    assert view.verticalScrollBar().value() == 0
    assert 'Search by title' in view.toPlainText()
    primary = box.findChild(QPushButton, 'primary')
    assert primary.text() == t('update.download_install' if can_install else 'update.open_page')
    for button in box.findChildren(QPushButton):
        assert button.width() >= button.sizeHint().width()
        assert box.rect().contains(button.geometry())
        assert not button.geometry().intersects(view.geometry())
    QTest.keyClick(box, Qt.Key.Key_Return)
    assert not box.isVisible() and box.result() == box.DialogCode.Rejected
    parent.deleteLater()


@pytest.mark.parametrize('action', ['install', 'compatible', 'page', 'escape', 'manual', 'fallback'])
def test_update_dialog_actions(app, action):
    from main_window_update import UpdateMixin
    from PyQt6.QtWidgets import QWidget
    from unittest.mock import Mock

    class Window(QWidget, UpdateMixin):
        pass

    window = Window()
    window.statusbar = Mock()
    window._start_update_download = Mock()
    info = dict(tag='v99.2', asset=None if action == 'fallback' else {'size': 42})
    if action == 'compatible':
        info['notes'] = '<!-- stellar-session-v1 -->'
    seen = []

    def choose():
        box = app.activeModalWidget()
        seen.append(box.findChild(QTextBrowser))
        if action in ('escape', 'manual'):
            QTest.keyClick(box, Qt.Key.Key_Escape)
        else:
            key = 'update.download_install' if action in ('install', 'compatible') else 'update.open_page'
            for button in box.findChildren(QPushButton):
                if button.text() == t(key):
                    button.click()
                    return
            box.reject()

    with patch('app_updater.can_self_update', return_value=True), \
            patch('app_config.update_config') as update, \
            patch('main_window_update.QDesktopServices.openUrl') as page:
        QTimer.singleShot(0, choose)
        window._on_update_check_result(info, auto=action != 'manual')
        assert seen == [None]
        assert page.called == (action in ('page', 'fallback'))
        assert update.called == (action == 'escape')
        if action in ('install', 'compatible'):
            window._start_update_download.assert_called_once_with(
                dict(info['asset'], session_protocol_v1=action == 'compatible'))
        else:
            window._start_update_download.assert_not_called()
    window.deleteLater()


def test_update_notes_and_keyboard_focus(app):
    from update_dialog import UpdateDialog

    notes = '# Stellar Smart Terminal v2.3\n\n## Library\n\n- Search by title'
    box = UpdateDialog(None, '2.2', 'v2.3', notes, True)
    box.show()
    app.processEvents()
    view = box.findChild(QTextBrowser)
    assert view.toPlainText().startswith('Library')
    cancel = box.findChild(QPushButton, 'cancel')
    primary = box.findChild(QPushButton, 'primary')
    assert box.focusWidget() is cancel
    with patch.object(QApplication, 'clipboard') as clipboard:
        copy = next(b for b in box.findChildren(QPushButton) if b.text() == t('explorer.copy'))
        QTest.mouseClick(copy, Qt.MouseButton.LeftButton)
        clipboard.return_value.setText.assert_called_once_with(notes)
    assert box.isVisible()
    cancel.setFocus()
    page = next(b for b in box.findChildren(QPushButton) if b.text() == t('update.open_page'))
    for target in (primary, page, copy, view, cancel, primary):
        QTest.keyClick(box.focusWidget(), Qt.Key.Key_Tab)
        assert box.focusWidget() is target
    for target in (cancel, view, copy, page, primary):
        QTest.keyClick(box.focusWidget(), Qt.Key.Key_Backtab)
        assert box.focusWidget() is target
    QTest.keyClick(primary, Qt.Key.Key_Return)
    assert not box.isVisible() and box.result() == box.DialogCode.Accepted
    box.deleteLater()


@pytest.mark.parametrize('language', SUPPORTED_LANGUAGES)
def test_update_status_layout(app, language):
    from PyQt6.QtWidgets import QLabel, QWidget
    from update_dialog import UpdateStatusDialog

    set_language(language)
    parent = QWidget()
    error = '<b>timeout</b>' + 'x' * 4000
    for index, (title, body, options) in enumerate([
        (t('update.check_failed'), t('update.rate_limit'), dict(action='notice.retry', error=error)),
        (t('update.download_failed'), '', dict(action='notice.retry', error='Timeout')),
        (t('update.title'), t('update.up_to_date', version='2.1'), {}),
        (t('update.downloading'), '', dict(downloading=True)),
        (*t('update.restart_confirm').splitlines(), dict(action='notice.restart', reopen=True)),
    ]):
        parent.current_theme = '暗夜紫' if index % 2 == 0 else '浅色'
        box = UpdateStatusDialog(parent, title, body, **options)
        box.show()
        app.processEvents()
        for button in box.findChildren(QPushButton):
            assert box.rect().contains(button.geometry())
            assert button.width() >= button.sizeHint().width()
        for label in box.findChildren(QLabel):
            if label.isVisible() and label.wordWrap():
                assert label.height() >= label.heightForWidth(label.width())
        if options.get('error') == error:
            detail = box.findChild(QTextBrowser)
            assert detail.toPlainText() == error
            assert detail.verticalScrollBar().maximum() > 0
            with patch.object(QApplication, 'clipboard') as clipboard:
                box.findChild(QPushButton, 'link').click()
                clipboard.return_value.setText.assert_called_once_with(error)
        if 'reopen' in options:
            assert box.reopen.isChecked()
            box.reopen.click()
            assert not box.reopen.isChecked()
        if options.get('downloading'):
            box.set_progress(100, 0)
            assert box.bar.maximum() == 0
            box.set_progress(12, 24)
            assert box.bar.value() == 50
        QTest.keyClick(box, Qt.Key.Key_Return)
        assert not box.isVisible() and box.result() == box.DialogCode.Rejected
    parent.deleteLater()


@pytest.mark.parametrize('cancel', ['escape', 'close', 'button'])
def test_update_cancel_before_queued_completion(app, tmp_path, cancel):
    from unittest.mock import Mock
    from PyQt6.QtWidgets import QWidget
    from main_window_update import UpdateMixin
    from app_updater import UpdateDownloader

    class Window(QWidget, UpdateMixin):
        pass

    window = Window()
    window.statusbar = Mock()
    directory = tmp_path / 'stellar_update_example'
    directory.mkdir()
    with patch.object(UpdateDownloader, 'start'), patch.object(UpdateDownloader, 'cancel') as stop, \
            patch.object(window, '_exec_update_status') as prompt:
        window._start_update_download({'browser_download_url': 'https://example.invalid/file.zip'})
        worker = window._update_downloader
        worker.workdir = str(directory)
        box = window._update_progress
        if cancel == 'escape':
            QTest.keyClick(box, Qt.Key.Key_Escape)
        elif cancel == 'button':
            box.findChild(QPushButton, 'cancel').click()
        else:
            box.close()
        stop.assert_called_once()
        worker.progress.emit(100, 100)
        worker.finished_ok.emit(str(directory / 'example.zip'))
        worker.finished.emit()
        prompt.assert_not_called()
        assert not directory.exists()
    window.deleteLater()


@pytest.mark.parametrize('saved', [None, False, True])
def test_update_download_retry_and_restart_preference(app, saved, tmp_path, monkeypatch):
    monkeypatch.setenv('STELLAR_SESSION_HOME', str(tmp_path / 'hosts'))
    from unittest.mock import Mock
    from PyQt6.QtWidgets import QWidget
    from main_window_update import UpdateMixin
    from app_updater import UpdateDownloader

    class Window(QWidget, UpdateMixin):
        pass

    window = Window()
    window.statusbar = Mock()
    window.tab_terminals = {}
    window._finish_recording_saves = Mock(return_value=True)
    window._stash_windows_for_restore = Mock()
    window._close_all_windows_as_batch = Mock()
    config = {} if saved is None else {'update_reopen_windows': saved}
    seen = []

    def choose():
        dialog = app.activeModalWidget()
        if hasattr(dialog, 'reopen'):
            seen.append(dialog.reopen.isChecked())
            dialog.reopen.setFocus()
            QTest.keyClick(dialog.reopen, Qt.Key.Key_Space)
        QTest.mouseClick(dialog.findChild(QPushButton, 'primary'), Qt.MouseButton.LeftButton)

    with patch.object(UpdateDownloader, 'start'), \
            patch('app_config.read_config', return_value=config), \
            patch('app_config.update_config') as save, \
            patch('app_updater.install_and_restart', return_value=True) as install:
        window._start_update_download({'browser_download_url': 'https://example.invalid/app.zip'})
        first = window._update_downloader
        QTimer.singleShot(0, choose)
        first.error.emit('Connection interrupted')
        second = window._update_downloader
        assert first is not second
        first.finished.emit()
        second.progress.emit(15, 20)
        assert window._update_progress.bar.value() == 75
        QTimer.singleShot(0, choose)
        second.finished_ok.emit('example.zip')
        second.finished.emit()
        assert seen == [saved is not False]
        window._finish_recording_saves.assert_called_once_with(can_cancel=True)
        assert save.call_args_list[0].args[0] == {'update_reopen_windows': not seen[0]}
        if seen[0]:
            assert save.call_args.args[0]['update_restore_windows']['skip'] is True
        assert window._stash_windows_for_restore.called == (not seen[0])
        install.assert_called_once()
        window._close_all_windows_as_batch.assert_called_once()
    window.deleteLater()


@pytest.mark.parametrize('language', SUPPORTED_LANGUAGES)
def test_translated_standard_buttons_fit_model_settings_prompt(app, language):
    from dialogs import LLMConfigDialog
    set_language(language)
    parent = LLMConfigDialog([{'name': 'Garden'}])
    box = MessageBox(parent)
    try:
        box.setWindowTitle(t('llm.config_title'))
        box.setText(t('llm.save_changes'))
        box.setIcon(MessageBox.Icon.Question)
        box.setStandardButtons(B.Save | B.Discard | B.Cancel)
        box.setDefaultButton(B.Cancel)
        box.show()
        # X11 may still report the initial 100 px window and zero-height
        # buttons before the window manager applies MessageBox._fit_content.
        from time import monotonic
        deadline = monotonic() + 3
        while True:
            QTest.qWait(10)
            if box.size() == box.minimumSize() and all(b.height() > 0 for b in box.buttons()):
                break
            if monotonic() >= deadline:
                pytest.fail(f'Unsettled prompt: {box.size()}, requested {box.minimumSize()}')
        assert box.button(B.Discard).text() == t('git.menu_discard')
        for button in box.buttons():
            assert button.width() >= button.minimumSizeHint().width()
            assert button.mapTo(box, button.rect().topRight()).x() < box.width()
    finally:
        box.reject()
        parent.deleteLater()


@pytest.mark.parametrize('language', SUPPORTED_LANGUAGES)
def test_remote_reconnect_prompt(app, language):
    from remote_explorer_widget import RemoteExplorerPanel
    set_language(language)
    panel = RemoteExplorerPanel(theme={})
    host = SimpleNamespace(alias='library-timeout-' + 'x' * 150 + '-west')
    panel._last_connected_host = host
    error = f"{t('ssh.reconnect_failed')} ({host.alias}): [Errno None] Unable to connect to port 22"
    copied = []

    def inspect(box):
        box.show()
        app.processEvents()
        assert box.text() == t('remote.ssh_reconnect_failed_title')
        assert box.informativeText().startswith('library-')
        assert box.informativeText().endswith('-west\n\n' + t('remote.ssh_unreachable'))
        assert box.defaultButton() == box.button(B.Retry)
        assert box.defaultButton().text() == t('remote.reconnect')
        assert box.escapeButton() == box.button(B.Cancel)
        details = box.findChild(QPlainTextEdit)
        toggle = next(b for b in box.findChildren(QPushButton) if b.isCheckable())
        assert details.isHidden()
        for expanded in (True, False, True):
            toggle.click()
            app.processEvents()
            assert details.isVisible() == expanded
            assert not toggle.geometry().intersects(box.button(B.Cancel).parentWidget().geometry())
        copy = next(b for b in box.findChildren(QPushButton) if b.text() == t('explorer.copy'))
        with patch.object(QApplication, 'clipboard', return_value=SimpleNamespace(setText=copied.append)):
            copy.click()
        assert copied == [error] and box.isVisible()
        panel._toast_error(error)
        QTest.keyClick(box, Qt.Key.Key_Escape)
        return box.result()

    with patch.object(MessageBox, 'exec', inspect), patch.object(panel, '_reconnect_to') as retry:
        panel._toast_error(error)
        retry.assert_not_called()
    assert copied == [error] and not panel._reconnect_dialog_open
    panel.deleteLater()


@pytest.mark.parametrize('error,reason', [
    ('Connection timed out', 'remote.ssh_timeout'),
    ('Authentication failed', 'remote.ssh_auth'),
    ('Host key verification failed', 'remote.ssh_host_key'),
    ('Connection refused', 'remote.ssh_refused'),
    ('No route to host', 'remote.ssh_unreachable'),
    ('Unknown', 'notice.ssh'),
])
def test_remote_connection_reason(app, error, reason):
    from remote_explorer_widget import RemoteExplorerPanel
    assert RemoteExplorerPanel._connection_hint(error) == t(reason)


@pytest.mark.parametrize('stale', [False, True])
def test_remote_disconnect_return_targets_current_session(app, stale):
    from remote_explorer_widget import RemoteExplorerPanel
    panel = RemoteExplorerPanel(theme={})
    host = panel._last_connected_host = SimpleNamespace(alias='library')

    def confirm(box):
        box.show()
        app.processEvents()
        assert box.text() == t('remote.disconnected_title')
        assert box.informativeText() == 'library\n\n' + t('remote.ssh_lost')
        if stale:
            panel._top_level_gen += 1
        QTest.keyClick(box, Qt.Key.Key_Return)
        return box.result()

    with patch.object(MessageBox, 'exec', confirm), patch.object(panel, '_reconnect_to') as retry:
        panel._toast_error('Connection reset by peer')
        if stale:
            retry.assert_not_called()
        else:
            retry.assert_called_once_with(host)
    panel.deleteLater()


@pytest.mark.parametrize('theme,language', [('暗夜紫', 'en'), ('浅色', 'zh'), ('深蓝', 'fr')])
def test_update_plan_groups_and_safe_default(app, theme, language):
    from PyQt6.QtWidgets import QWidget
    from session_update import PlanItem
    from update_dialog import UpdatePlanDialog

    set_language(language)
    parent = QWidget()
    parent.current_theme = theme
    items = [PlanItem('reconnect', 'Atlas', '#abcdef'),
             PlanItem('background', 'Map', '#123abc · 30 min'),
             PlanItem('stop', '<b>Oak</b> & ' + 'x' * 240)] * 20
    dialog = UpdatePlanDialog(parent, items, True)
    dialog.show()
    app.processEvents()
    view = dialog.findChild(QTextBrowser)
    text = view.toPlainText()
    assert text.index('<b>Oak</b> &') < text.index('Atlas') < text.index('Map')
    assert text.count('#abcdef') == text.count('30 min') == 20
    assert text.count('· 20') == 3
    assert view.horizontalScrollBar().maximum() == 0
    for width in (440, 360, 620):
        dialog.resize(width, dialog.height())
        app.processEvents()
        assert view.document().size().width() <= view.viewport().width()
        assert view.horizontalScrollBar().maximum() == 0
    assert view.verticalScrollBar().maximum() > 0
    cancel = dialog.findChild(QPushButton, 'cancel')
    assert cancel.isDefault()
    QTest.keyClick(dialog, Qt.Key.Key_Return)
    assert not dialog.isVisible() and dialog.result() == 0
    dialog.show()
    QTest.keyClick(cancel, Qt.Key.Key_Tab)
    primary = dialog.findChild(QPushButton, 'primary')
    assert dialog.focusWidget() is primary
    QTest.keyClick(primary, Qt.Key.Key_Return)
    assert dialog.result() == 1
