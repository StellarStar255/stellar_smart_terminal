"""Exercise the model settings editor without touching saved profiles."""
import os
from unittest.mock import patch

import pytest
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QDialogButtonBox

from dialogs import LLMConfigDialog, QMessageBox

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
B = QMessageBox.StandardButton


@pytest.fixture(scope='session')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def editor(app):
    profiles = [{'name': 'Garden', 'model': 'oak'}, {'name': 'Meadow', 'model': 'elm'}]
    dialog = LLMConfigDialog(profiles, window_scope=True, window_proxy='')
    dialog.show()
    app.processEvents()
    yield dialog
    dialog.reject()
    dialog.deleteLater()
    assert profiles == [{'name': 'Garden', 'model': 'oak'}, {'name': 'Meadow', 'model': 'elm'}]


@pytest.mark.parametrize('escape', [False, True])
@pytest.mark.parametrize('choice', [B.Save, B.Discard, B.Cancel, 'escape', 'return'])
def test_unsaved_settings(editor, escape, choice):
    editor.model_edit.setText('cedar')
    editor.git_chip.click()
    observed = []

    def respond():
        box = QApplication.activeModalWidget()
        if isinstance(box, QMessageBox):
            observed.append((box.standardButtons(), box.defaultButton() is box.button(B.Cancel)))
            if choice in ('escape', 'return'):
                QTest.keyClick(box, Qt.Key.Key_Escape if choice == 'escape' else Qt.Key.Key_Return)
            else:
                box.button(choice).click()

    QTimer.singleShot(0, respond)
    if escape:
        QTest.keyClick(editor.model_edit, Qt.Key.Key_Escape)
    else:
        editor.close()
    assert observed == [(B.Save | B.Discard | B.Cancel, True)]
    assert editor.isVisible() == (choice not in (B.Save, B.Discard))
    assert (editor.result() == QDialog.DialogCode.Accepted) == (choice == B.Save)
    assert editor.model_edit.text() == 'cedar'
    assert editor.get_configs()[0]['for_git']


@pytest.mark.parametrize('button', [QDialogButtonBox.StandardButton.Cancel, QDialogButtonBox.StandardButton.Ok])
def test_explicit_buttons_skip_prompt(editor, button):
    editor.git_chip.click()
    with patch.object(QMessageBox, 'question') as ask:
        editor.findChild(QDialogButtonBox).button(button).click()
        ask.assert_not_called()
    assert not editor.isVisible()
    assert (editor.result() == QDialog.DialogCode.Accepted) == (button == QDialogButtonBox.StandardButton.Ok)


def test_reverted_edits_and_navigation_skip_prompt(editor):
    editor.config_list.setCurrentRow(1)
    editor.adv_toggle.click()
    editor.model_edit.setText('cedar')
    editor.model_edit.setText('elm')
    editor.git_chip.click()
    editor.git_chip.click()
    with patch.object(QMessageBox, 'question') as ask:
        QTest.keyClick(editor.model_edit, Qt.Key.Key_Escape)
        ask.assert_not_called()
    assert not editor.isVisible()


@pytest.mark.parametrize('change', ['role', 'default', 'add', 'proxy', 'reorder'])
def test_non_text_edits_prompt(editor, change):
    editor.config_list.setCurrentRow(1)
    if change == 'role':
        editor.completion_chip.click()
    elif change == 'default':
        editor.default_chip.click()
    elif change == 'add':
        editor._add_config()
    elif change == 'proxy':
        editor._edit_proxy('8123')
    else:
        editor.config_list.model().moveRow(editor.config_list.rootIndex(), 1, editor.config_list.rootIndex(), 0)
    with patch.object(QMessageBox, 'question', return_value=B.Cancel) as ask:
        editor.close()
        ask.assert_called_once()
    assert editor.isVisible()


def test_failed_proxy_validation_keeps_editor_open(editor):
    editor._edit_proxy('localhost:99999')
    with (patch.object(QMessageBox, 'question', return_value=B.Save),
          patch('proxy_settings.remember'), patch.object(QMessageBox, 'warning') as warning):
        editor.close()
        warning.assert_called_once()
    assert editor.isVisible()
    assert editor.result() == QDialog.DialogCode.Rejected


@pytest.mark.parametrize('field,invalid,valid', [
    ('max_tokens_edit', '-1', '2048'), ('max_tokens_edit', '0', '1'),
    ('timeout_edit', '1.5', '45'), ('timeout_edit', '0', '1'),
    ('top_p_edit', 'nan', '0'), ('top_p_edit', '1.1', '1'),
    ('temperature_edit', 'inf', '2'), ('temperature_edit', '-0.1', '0.5'),
])
def test_invalid_number_survives_navigation_and_retry(editor, field, invalid, valid):
    edit = getattr(editor, field)
    edit.setText(invalid)
    editor.config_list.setCurrentRow(1)
    with (patch.object(QMessageBox, 'question', return_value=B.Save) as ask,
          patch.object(QMessageBox, 'warning') as warning):
        editor.close()
        ask.assert_called_once()
        warning.assert_called_once()
    assert editor.isVisible() and editor.adv_toggle.isChecked()
    assert editor.config_list.currentRow() == 0
    assert edit.text() == invalid
    edit.setText(valid)
    editor.accept()
    assert editor.result() == QDialog.DialogCode.Accepted
    assert editor.get_configs()[0][field.removesuffix('_edit')] == float(valid)


def test_delete_invalid_profile_then_close(editor):
    editor._add_config()
    editor.max_tokens_edit.setText('-1')
    with patch.object(QMessageBox, 'question', return_value=B.Yes) as ask:
        editor._delete_config()
        editor.close()
        ask.assert_called_once()
    assert not editor.isVisible()


def test_import_nonpositive_limits_cannot_invalidate_all_profiles(editor):
    from config_schema import validate_settings
    for bad in (-1, 0, 'invalid', float('inf')):
        cfg = editor._sanitize_config({'name': 'Sprout', 'timeout': bad, 'max_tokens': bad})
        validate_settings({'llm_configs': [*editor.get_configs(), cfg]})


@pytest.mark.parametrize('imported', [False, True])
def test_first_profile_after_deleting_all_is_default(editor, imported):
    with patch.object(QMessageBox, 'question', return_value=B.Yes):
        editor._delete_config()
        editor._delete_config()
    assert not editor.get_configs()
    if imported:
        with patch('dialogs.QApplication.clipboard') as clipboard:
            clipboard.return_value.text.return_value = '[{"name": "Forest"}, {"name": "Pond"}]'
            editor._paste_as_json()
        editor.config_list.setCurrentRow(0)
    else:
        editor._add_config()
    assert editor.default_index == 0
    assert editor.default_chip.isChecked()
    assert '★' in editor.config_list.item(0).text()
    editor.accept()
    assert editor.get_default_index() == 0


def test_settings_close_shortcut_from_field_preserves_edits(app, editor):
    from app import HoverToolTipPlacement
    event_filter = HoverToolTipPlacement(app)
    app.installEventFilter(event_filter)
    try:
        editor.api_key_edit.setText('sample-key')
        with patch.object(QMessageBox, 'question', return_value=B.Cancel) as question:
            QTest.keyClick(editor.api_key_edit, Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
            question.assert_called_once()
            assert 'sample-key' not in question.call_args.args[2]
        assert editor.isVisible()
        assert editor.api_key_edit.text() == 'sample-key'
    finally:
        app.removeEventFilter(event_filter)
        event_filter.deleteLater()


def test_inactive_cli_draft_does_not_trigger_prompt_after_reverting_provider(editor):
    cli_index = editor.source_combo.findData('codex')
    editor.source_combo.setCurrentIndex(cli_index)
    editor.timeout_edit.setText('-1')
    editor.source_combo.setCurrentIndex(0)
    assert editor.timeout_edit.text() == '30'
    editor.source_combo.setCurrentIndex(cli_index)
    assert editor.timeout_edit.text() == '-1'
    with patch.object(QMessageBox, 'warning') as warning:
        editor.accept()
        warning.assert_called_once()
    assert editor.isVisible()
    editor.source_combo.setCurrentIndex(0)
    with patch.object(QMessageBox, 'question') as question:
        editor.close()
        question.assert_not_called()
    assert not editor.isVisible()


@pytest.mark.parametrize('upgrade', [False, True])
def test_model_settings_save_and_restart(app, tmp_path, monkeypatch, upgrade):
    """Open the real editor, save with Escape, then reload from disk in a new window."""
    import app_config
    from i18n import t
    from main_window import MainWindow

    monkeypatch.setattr(app_config, 'get_config_path', lambda: tmp_path / 'settings.json')
    if upgrade:
        assert app_config.update_config({'llm_configs': [
            {'name': 'Garden', 'model': 'oak', 'max_tokens': -1},
            {'name': 'Meadow', 'model': 'elm', 'for_completion': True}]})
    observed = []

    def save():
        box = app.activeModalWidget()
        if isinstance(box, QMessageBox):
            observed.append(box.defaultButton() is box.button(B.Cancel))
            box.button(B.Save).click()

    def edit():
        dialog = app.activeModalWidget()
        if not isinstance(dialog, LLMConfigDialog):
            return
        observed.append(dialog.max_tokens_edit.text() == '4096')
        dialog.api_base_edit.setText('https://api.deepseek.com/v1')
        dialog.model_edit.setText('deepseek-flash')
        dialog.adv_toggle.click()
        dialog.max_tokens_edit.selectAll()
        QTest.keyClicks(dialog.max_tokens_edit, '512')
        dialog.git_chip.click()
        observed.append(dialog.token_limits.text() == t('llm.token_limits', git=512, completion=256))
        QTimer.singleShot(0, save)
        QTest.keyClick(dialog.max_tokens_edit, Qt.Key.Key_Escape)
        if dialog.isVisible():
            dialog.reject()

    def close_window(window):
        from PyQt6.QtCore import QEvent
        window._force_closing = True
        window.close()
        window.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    win = MainWindow()
    try:
        QTimer.singleShot(0, edit)
        win._show_llm_config()
        assert observed == [True, True, True]
        assert win.get_git_llm_config()['max_tokens'] == 512
    finally:
        close_window(win)
    reopened = MainWindow()
    try:
        profile = reopened.get_git_llm_config()
        assert profile['model'] == 'deepseek-flash' and profile['max_tokens'] == 512
        assert profile['for_git']
        if upgrade:
            assert reopened.get_completion_llm_config()['model'] == 'elm'
    finally:
        close_window(reopened)
