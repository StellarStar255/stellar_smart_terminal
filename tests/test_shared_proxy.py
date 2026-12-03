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
