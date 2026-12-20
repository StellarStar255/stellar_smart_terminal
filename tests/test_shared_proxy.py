"""Address book changes are shared while routing remains scoped to a window."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from unittest.mock import patch
from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication
import pytest

import app_config
import proxy_settings
from dialogs import LLMConfigDialog
from main_window import MainWindow


@pytest.fixture
def windows(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, 'get_config_path', lambda: tmp_path / 'config.json')
    app_config.update_config({'git_proxy': 'localhost:8111', 'llm_configs': [
        {'name': 'Catalog', 'model': 'demo', 'proxy': '8112'}]})
    app = QApplication.instance() or QApplication([])
    # Scope deferred workspace checkpoints to this temporary configuration.
    monkeypatch.setattr(app, '_ws_checkpoint_timer', None, raising=False)
    a, b = MainWindow(), MainWindow()
    a.show()
    b.show()
    app.processEvents()
    try:
        yield a, b
    finally:
        for win in (a, b):
            win._force_closing = True
            win.close()
            win.deleteLater()
        if app._ws_checkpoint_timer is not None:
            app._ws_checkpoint_timer.stop()
            app._ws_checkpoint_timer.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_git_and_ai_share_choices_but_windows_route_independently(windows):
    a, b = windows
    ga, gb = a._ensure_git_panel(), b._ensure_git_panel()
    assert proxy_settings.history() == ['http://localhost:8111', 'http://127.0.0.1:8112']
    ga._apply_proxy_choice('8221')
    assert gb.git_manager.get_proxy() == 'http://localhost:8111'
    assert gb._get_proxy_history()[-1] == ga.git_manager.get_proxy()
    assert a.get_git_llm_config()['proxy'] == a.get_completion_llm_config()['proxy'] == ga.git_manager.get_proxy()
    assert b.get_git_llm_config()['proxy'] == '8112'

    def choose(dialog):
        dialog.proxy_combo.showPopup()
        index = dialog.proxy_combo.findData('http://127.0.0.1:8221')
        assert index >= 0
        dialog.proxy_combo.hidePopup()
        dialog.proxy_edit.setText('8222')
        dialog.proxy_edit.textEdited.emit('8222')
        dialog.accept()
        return dialog.result()

    newer_profiles = [dict(b.llm_configs[0], model='updated-demo')]
    app_config.update_config({'llm_configs': newer_profiles})
    with patch.object(LLMConfigDialog, 'exec', choose):
        b._show_llm_config()
    assert b.get_git_llm_config()['proxy'] == gb.git_manager.get_proxy() == 'http://127.0.0.1:8222'
    assert a.get_git_llm_config()['proxy'] == 'http://127.0.0.1:8221'
    assert ga._get_proxy_history()[-1] == gb.git_manager.get_proxy()
    assert app_config.read_config()['llm_configs'] == newer_profiles

    snapshot = next(s for s in MainWindow._collect_windows_snapshot() if s['window_id'] == a._workspace_id)
    ga._apply_proxy_choice('')
    assert proxy_settings.request_proxy(a.get_git_llm_config()) == ''
    assert b.get_git_llm_config()['proxy'].endswith(':8222')
    a._apply_restored_window_state(snapshot, apply_geometry=False)
    assert a.get_git_llm_config()['proxy'].endswith(':8221')
    assert proxy_settings.replace(a._window_proxy, 'http://localhost:8223')
    assert a.get_git_llm_config()['proxy'] == ga.git_manager.get_proxy() == 'http://localhost:8223'
    assert gb.git_manager.get_proxy().endswith(':8222')
    assert proxy_settings.replace(b._window_proxy, '')
    assert gb.git_manager.get_proxy() == '' and b.get_git_llm_config()['_direct_proxy']
    assert 'http://127.0.0.1:8222' not in ga._get_proxy_history()


def test_cancel_proxy_dialog_and_disable_inherited_proxy(windows, monkeypatch):
    a, _ = windows
    ga = a._ensure_git_panel()
    ga._apply_proxy_choice('8221')

    def cancel(dialog):
        dialog._edit_proxy('8226')
        dialog.reject()
        return dialog.result()

    with patch.object(LLMConfigDialog, 'exec', cancel):
        a._show_llm_config()
    assert ga.git_manager.get_proxy().endswith(':8221')
    assert not any(p.endswith(':8226') for p in proxy_settings.history())
    ga._apply_proxy_choice('')
    cfg = a.get_completion_llm_config()
    monkeypatch.setenv('https_proxy', 'http://localhost:8221')
    env = os.environ.copy()
    proxy_settings.apply_env(env, proxy_settings.request_proxy(cfg))
    assert 'https_proxy' not in env and env['NO_PROXY'] == '*'
    assert proxy_settings.http_proxies(cfg)['https'] == ''
    assert os.environ['https_proxy'].endswith(':8221')


def test_explicit_proxy_overrides_inherited_bypass_for_child_only():
    inherited = {'NO_PROXY': '*', 'no_proxy': '.example.org'}
    env = inherited.copy()
    proxy_settings.apply_env(env, None)
    assert env == inherited
    url = 'http://127.0.0.1:8221'
    proxy_settings.apply_env(env, url)
    assert env['no_proxy'] == env['NO_PROXY'] == 'localhost,127.0.0.1,::1'
    assert env['https_proxy'] == env['HTTPS_PROXY'] == url


def test_settings_failed_write_keeps_draft_and_retries_atomically(windows):
    from dialogs import QMessageBox
    from i18n import t
    a, b = windows
    old = a._window_proxy
    original = app_config.read_config()
    buttons = QMessageBox.StandardButton

    def edit(dialog):
        dialog.show()
        dialog.model_edit.setText('cedar')
        dialog.git_chip.click()
        dialog._edit_proxy('8333')
        with (patch.object(app_config, 'atomic_write_json', return_value=False),
              patch.object(QMessageBox, 'question', return_value=buttons.Save),
              patch.object(QMessageBox, 'warning') as warn):
            dialog.close()
            warn.assert_called_once()
        assert dialog.isVisible() and dialog.model_edit.text() == 'cedar'
        assert a.llm_configs == original['llm_configs']
        assert a._window_proxy == old
        assert app_config.read_config() == original
        assert a.statusbar.currentMessage() != t('status.llm_config_saved')
        with patch.object(QMessageBox, 'question', return_value=buttons.Save):
            dialog.close()
        return dialog.result()

    with patch.object(LLMConfigDialog, 'exec', edit):
        a._show_llm_config()
    assert a.get_git_llm_config()['model'] == 'cedar'
    assert a._window_proxy == 'http://127.0.0.1:8333'
    assert a._window_proxy in proxy_settings.history()
    assert a.statusbar.currentMessage() == t('status.llm_config_saved')
    b._save_config()
    assert app_config.read_config()['llm_configs'] == a.llm_configs

    def reopen(dialog):
        assert dialog.model_edit.text() == 'cedar'
        assert dialog.git_chip.isChecked()
        dialog.reject()
        return dialog.result()

    with patch.object(LLMConfigDialog, 'exec', reopen):
        b._show_llm_config()


def test_settings_do_not_overwrite_concurrent_profile_edit(windows):
    from dialogs import QMessageBox
    from i18n import t
    a, b = windows

    def second(dialog):
        dialog.model_edit.setText('oak')
        dialog.accept()
        return dialog.result()

    def first(dialog):
        dialog.show()
        dialog.model_edit.setText('maple')
        with patch.object(LLMConfigDialog, 'exec', second):
            b._show_llm_config()
        with patch.object(QMessageBox, 'warning') as warning:
            dialog.accept()
            assert warning.call_args.args[2] == t('llm.settings_changed')
        assert dialog.isVisible() and dialog.model_edit.text() == 'maple'
        dialog.reject()
        return dialog.result()

    with patch.object(LLMConfigDialog, 'exec', first):
        a._show_llm_config()
    a._save_config()
    assert app_config.read_config()['llm_configs'][0]['model'] == 'oak'
