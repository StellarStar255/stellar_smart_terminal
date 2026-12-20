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
