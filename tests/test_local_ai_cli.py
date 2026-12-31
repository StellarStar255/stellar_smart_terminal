import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from PyQt6.QtWidgets import QApplication

import local_ai_cli
from ai_completion import CompletionWorker
from dialogs import LLMConfigDialog
from git_widget import _CommitMessageWorker

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    # Start a real child process without depending on CLI accounts or the network.
    script = tmp_path / 'assistant.py'
    script.write_text('''
import json, os, sys, time
from pathlib import Path
provider = sys.argv[1]
args = sys.argv[2:]
prompt = sys.stdin.read()
if provider == 'agy':
    assert '--sandbox' in args and '--input-format' in args
    message = json.loads(prompt)
    assert message['event'] == 'user'
    prompt = message['message']['content']
if 'CHECK_PROXY' in prompt:
    expected = 'http://127.0.0.1:10808'
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
        assert os.environ[name] == expected
if 'WAIT_FOR_CANCEL' in prompt:
    time.sleep(30)
if 'FAIL_LOGIN' in prompt:
    sys.stderr.write('authentication failed: secret fixture text')
    sys.exit(1)
reply = ' + value' if '<|CURSOR|>' in prompt else 'docs: update catalog'
if provider == 'codex':
    assert 'read-only' in args and '--ephemeral' in args
    Path(args[args.index('-o') + 1]).write_text(reply)
elif provider == 'gemini':
    assert 'json' == args[args.index('--output-format')+1]
    assert 'decision = "deny"' in Path(args[args.index('--admin-policy')+1]).read_text()
    assert '--skip-trust' in args and args[args.index('--allowed-mcp-server-names')+1]
    if prompt == 'INVALID_JSON':
        print('not json')
    elif prompt == 'MISSING_AUTH':
        print(json.dumps({'error':{'message':'Please set an Auth method', 'code':41}}))
        sys.exit(41)
    else:
        print(json.dumps({'response':reply}))
elif provider == 'agy':
    print(json.dumps({'event':'result','result':{'status':'OK','response':reply}}))
else:
    assert args[args.index('--tools')+1] == ''
    print(reply)
''', encoding='utf-8')
    popen = subprocess.Popen

    def start(argv, **kwargs):
        if argv[0] not in local_ai_cli.PROVIDERS:
            return popen(argv, **kwargs)
        assert Path(kwargs['cwd']).is_dir()
        assert 'docs: update catalog' not in argv
        return popen([sys.executable, str(script), *argv], **kwargs)

    monkeypatch.setattr(local_ai_cli, 'executable', lambda provider: provider)
    monkeypatch.setattr(subprocess, 'Popen', start)


@pytest.mark.parametrize('provider', local_ai_cli.PROVIDERS)
def test_git_and_completion_use_cli_without_api_fields(app, fake_cli, provider):
    config = {'cli': provider}
    worker = _CommitMessageWorker(config, '+sample', 'en')
    replies = []
    worker.succeeded.connect(replies.append)
    worker.run()
    assert replies == ['docs: update catalog']
    completion = CompletionWorker(config, 'x = n', '', 'python', 4)
    completion.done.connect(lambda gen, text: replies.append((gen, text)))
    completion.run()
    assert replies[-1] == (4, ' + value')


@pytest.mark.parametrize('provider', local_ai_cli.PROVIDERS)
def test_cli_model_and_effort_are_optional_and_scoped(provider):
    assert local_ai_cli.model_args(provider, None) == []
    options = {provider: {'model': 'sample-model', 'effort': 'high'}}
    if provider == 'gemini':
        with pytest.raises(ValueError):
            local_ai_cli.model_args(provider, options)
        assert local_ai_cli.model_args(provider, {provider: {'model': 'sample-model'}}) == ['--model', 'sample-model']
        return
    args = local_ai_cli.model_args(provider, options)
    assert args[:2] == ['--model', 'sample-model']
    assert args[2:] == (['-c', 'model_reasoning_effort="high"'] if provider == 'codex'
                        else ['--effort', 'high'])
    with pytest.raises(ValueError):
        local_ai_cli.model_args(provider, {provider: {'model': 'bad & value'}})


@pytest.mark.parametrize(('value', 'expected'), [
    ('', ''), (' 7897 ', 'http://127.0.0.1:7897'), ('10808', 'http://127.0.0.1:10808'),
    ('localhost:8080', 'http://localhost:8080'),
    ('socks5://[::1]:10808', 'socks5://[::1]:10808')])
def test_proxy_url(value, expected):
    assert local_ai_cli.proxy_url(value) == expected


@pytest.mark.parametrize(('prompt', 'key'), [('INVALID_JSON', 'llm.cli_failed'), ('MISSING_AUTH', 'llm.gemini_auth')])
def test_gemini_failure_does_not_become_generated_text(fake_cli, prompt, key):
    from i18n import t
    with pytest.raises(RuntimeError) as exc:
        local_ai_cli.generate('gemini', prompt, lambda: False)
    assert str(exc.value) == t(key, name='gemini')


def test_eligibility_network_failure_is_distinct_from_region_restriction():
    from i18n import t
    assert str(local_ai_cli._cli_failure('agy', b'Eligibility check failed: Post: EOF')) == t('llm.cli_network', name='agy')
    assert str(local_ai_cli._cli_failure('agy', b'not currently available in your location')) == t('llm.agy_region', name='agy')
    assert str(local_ai_cli._cli_failure('agy', b'403 UNSUPPORTED_LOCATION')) == t('llm.agy_region', name='agy')


@pytest.mark.parametrize('port', ['0', '65536', 'localhost:bad'])
def test_invalid_proxy_port_is_rejected(port):
    with pytest.raises(ValueError):
        local_ai_cli.proxy_url(port)


@pytest.mark.parametrize('provider', local_ai_cli.PROVIDERS)
def test_cli_proxy_port_overrides_inherited_proxy(fake_cli, monkeypatch, provider):
    monkeypatch.setenv('https_proxy', 'http://localhost:8888')
    assert local_ai_cli.generate(provider, 'CHECK_PROXY', lambda: False, proxy='10808')
    assert os.environ['https_proxy'] == 'http://localhost:8888'


def test_cli_settings_round_trip_and_timeout(app):
    profile = {'name': 'Catalog', 'cli': 'codex', 'timeout': 30}
    dialog = LLMConfigDialog([profile])
    try:
        dialog.cli_model.setText('sample-model')
        dialog.cli_effort.setCurrentIndex(dialog.cli_effort.findData('medium'))
        dialog._cli_options_changed()
        assert dialog.timeout_edit.text() == '120'
        dialog.timeout_edit.setText('55')
        for cli in ('agy', 'codex'):
            dialog.source_combo.setCurrentIndex(dialog.source_combo.findData(cli))
            if cli == 'agy':
                assert dialog.cli_model.text() == ''
                assert dialog.cli_effort.currentData() == ''
        assert dialog.cli_model.text() == 'sample-model'
        assert dialog.cli_effort.currentData() == 'medium'
        saved = dialog.get_configs()[0]
        imported = dialog._sanitize_config(dialog._saved_profile(saved))
        assert imported['cli_options'] == saved['cli_options']
        assert local_ai_cli.cli_timeout(imported) == 55
        assert local_ai_cli.cli_timeout({'timeout': 65}) == 65
        assert local_ai_cli.cli_timeout({'cli_timeout': 30}) == 30
        assert saved['timeout'] == 30
    finally:
        dialog.deleteLater()


def test_cancel_timeout_and_authentication_error(fake_cli):
    start = time.monotonic()
    assert local_ai_cli.generate('codex', 'WAIT_FOR_CANCEL', lambda: time.monotonic()-start > .2) == ''
    assert time.monotonic() - start < 5
    with pytest.raises(RuntimeError):
        local_ai_cli.generate('agy', 'WAIT_FOR_CANCEL', lambda: False, timeout=.2)
    with pytest.raises(RuntimeError) as error:
        local_ai_cli.generate('claude', 'FAIL_LOGIN', lambda: False)
    assert 'claude' in str(error.value) and 'fixture text' not in str(error.value)


def test_provider_switch_preserves_api_and_exports_cli_only(app):
    original = {'name':'Catalog', 'api_base':'https://example.invalid/v1',
                'model':'demo', 'api_key':'example-key', 'for_git':True}
    dialog = LLMConfigDialog([original])
    try:
        for provider in local_ai_cli.PROVIDERS:
            dialog.source_combo.setCurrentIndex(dialog.source_combo.findData(provider))
            assert not dialog.api_key_edit.isVisibleTo(dialog)
            cfg = dialog.get_configs()[0]
            assert cfg['cli'] == provider and cfg['for_git']
            exported = dialog._saved_profile(cfg)
            assert 'api_key' not in exported and 'api_base' not in exported
            assert dialog._sanitize_config(json.loads(json.dumps(exported)))['cli'] == provider
        dialog.source_combo.setCurrentIndex(0)
        assert dialog.api_key_edit.isVisibleTo(dialog)
        assert dialog.get_configs()[0]['api_key'] == original['api_key']
        assert 'cli' not in dialog.get_configs()[0]
    finally:
        dialog.deleteLater()


def test_settings_tests_cli_and_ignores_result_after_switch(app, monkeypatch):
    import threading
    from PyQt6.QtTest import QTest
    from i18n import t

    monkeypatch.setattr(local_ai_cli, 'executable', lambda provider: provider)
    started = threading.Event()
    stopped = threading.Event()

    def generate(provider, prompt, cancelled, **kwargs):
        if provider == 'codex':
            started.set()
            deadline = time.monotonic() + 3
            while not cancelled() and time.monotonic() < deadline:
                time.sleep(.01)
            stopped.set()
        return 'OK'

    monkeypatch.setattr(local_ai_cli, 'generate', generate)
    dialog = LLMConfigDialog([{'cli': 'codex', 'name': 'First'}, {'cli': 'agy', 'name': 'Second'}])
    try:
        dialog.show()
        dialog.test_cli_btn.click()
        assert started.wait(1)
        assert not dialog.test_cli_btn.isEnabled()
        dialog.config_list.setCurrentRow(1)
        assert stopped.wait(1)
        app.processEvents()
        assert dialog.cli_status.text() == t('llm.cli_ready', name='agy')
        dialog.test_cli_btn.click()
        for _ in range(100):
            if dialog.test_cli_btn.isEnabled():
                break
            QTest.qWait(10)
        assert dialog.cli_status.text() == t('llm.cli_verified', name='agy')
    finally:
        dialog.reject()
        dialog.deleteLater()


@pytest.mark.parametrize(('cli', 'diagnostic', 'key'), [
    ('claude', b'Not logged in \xc2\xb7 Please run /login', 'llm.cli_login_required'),
    ('codex', b'401 Unauthorized: Missing bearer or basic authentication in header', 'llm.cli_login_required'),
    ('claude', b'OAuth token has been revoked', 'llm.cli_revoked'),
    ('codex', b'connect: connection refused', 'llm.cli_network'),
    ('claude', b'407 Proxy Authentication Required', 'llm.cli_network'),
    ('claude', b'account is not eligible', 'llm.cli_auth'),
    ('codex', b'unknown failure, request id 74012', 'llm.cli_failed'),
])
def test_cli_login_diagnostics(cli, diagnostic, key):
    from i18n import t
    command = 'claude auth login' if cli == 'claude' else 'codex login'
    assert str(local_ai_cli._cli_failure(cli, diagnostic)) == t(key, name=cli, command=command)


def test_model_picker_keeps_defaults_custom_text_and_provider_boundaries(app, monkeypatch):
    from PyQt6.QtTest import QTest
    import threading

    ready = threading.Event()
    def discover(cli):
        if cli == 'gemini':
            ready.wait(2)
        return [cli + '-example']
    monkeypatch.setattr(local_ai_cli, 'model_choices', discover)
    dialog = LLMConfigDialog([{'name': 'Demo', 'cli': 'codex', 'cli_options':
                               {'codex': {'model': 'saved-example'}}}])
    combo = dialog.cli_model_combo
    try:
        assert combo.currentText() == 'saved-example'
        combo.setCurrentIndex(combo.findData('codex-example'))
        combo.activated.emit(combo.currentIndex())
        assert dialog.get_configs()[0]['cli_options']['codex']['model'] == 'codex-example'
        dialog.source_combo.setCurrentIndex(dialog.source_combo.findData('gemini'))
        QTest.keyClicks(dialog.cli_model, 'custom-example')
        ready.set()
        for _ in range(100):
            if combo.findData('gemini-example') >= 0:
                break
            QTest.qWait(10)
        assert combo.findData('gemini-example') >= 0
        assert combo.currentText() == 'custom-example'
        assert combo.findData('codex-example') < 0
        dialog.source_combo.setCurrentIndex(dialog.source_combo.findData('claude'))
        assert combo.findData('claude-example') >= 0
        dialog.source_combo.setCurrentIndex(dialog.source_combo.findData('gemini'))
        assert combo.currentText() == 'custom-example'
        combo.setCurrentIndex(0)
        combo.activated.emit(0)
        assert combo.currentText() == ''
        assert local_ai_cli.model_args('gemini', dialog.get_configs()[0]['cli_options']) == []
    finally:
        ready.set()
        dialog.reject()
        dialog.deleteLater()


def test_codex_model_picker_reads_visible_models(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    cache = tmp_path / 'models_cache.json'
    cache.write_text(json.dumps({'models': [
        {'visibility':'list', 'slug':'example-model'}, {'visibility':'hide', 'slug':'hidden-example'}]}))
    assert local_ai_cli.model_choices('codex') == ['example-model']
    cache.write_text('{')
    assert local_ai_cli.model_choices('codex')


def test_existing_invalid_options_do_not_break_other_profiles(app):
    profiles = [
        {'name': 'Current', 'cli': 'claude'},
        {'name': 'Damaged', 'cli': 'codex', 'cli_options': None},
        {'name': 'Legacy', 'cli_options': {'claude': {'model': []}, 'codex': 'bad'}},
    ]
    dialog = LLMConfigDialog(profiles)
    try:
        combo = dialog.cli_model_combo
        assert combo.findData('sonnet') > 0
        combo.setCurrentIndex(combo.findData('sonnet'))
        combo.activated.emit(combo.currentIndex())
        dialog.accept()
        restored = LLMConfigDialog(dialog.get_configs())
        try:
            assert restored.cli_model.text() == 'sonnet'
            assert local_ai_cli.model_args('claude', restored.get_configs()[0]['cli_options']) == ['--model', 'sonnet']
        finally:
            restored.deleteLater()
        assert profiles[1]['cli_options'] is None
    finally:
        dialog.deleteLater()


def test_gemini_catalog_reply_after_switch_keeps_other_provider(app, monkeypatch):
    from PyQt6.QtTest import QTest
    import threading
    ready = threading.Event()
    def discover(cli):
        if cli == 'gemini':
            ready.wait(2)
        return [cli + '-test-model']
    monkeypatch.setattr(local_ai_cli, 'model_choices', discover)
    d = LLMConfigDialog([{'name': 'Demo', 'cli': 'gemini'}])
    try:
        d.source_combo.setCurrentIndex(d.source_combo.findData('claude'))
        ready.set()
        for _ in range(100):
            if 'gemini-test-model' in d._model_choices['gemini']:
                break
            QTest.qWait(10)
        assert d.cli_model_combo.findData('gemini-test-model') == -1
        d.source_combo.setCurrentIndex(d.source_combo.findData('gemini'))
        assert d.cli_model_combo.findData('gemini-test-model') > 0
        assert d.cli_model_combo.findData('auto') > 0
    finally:
        ready.set()
        d.deleteLater()


@pytest.mark.parametrize(('output', 'expected'), [
    ('no catalog', []),
    ('{"error":"unavailable"}', []),
    ('[{"modelId":"demo-1"},{"id":"missing-id"},{"modelId":"demo-1"},{"modelId":"bad id"},null]', ['demo-1']),
])
def test_gemini_discovery_filters_unusable_entries(monkeypatch, output, expected):
    monkeypatch.setattr(local_ai_cli, 'executable', lambda provider: 'example-cli')
    monkeypatch.setattr(subprocess, 'run', lambda args, **kw: subprocess.CompletedProcess(args, 0, output))
    assert local_ai_cli.model_choices('gemini') == expected


@pytest.mark.parametrize('edit', ['model', 'timeout', 'profile'])
def test_cli_connection_result_belongs_to_tested_settings(app, monkeypatch, edit):
    import threading
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from i18n import t

    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(local_ai_cli, 'executable', lambda cli: cli)
    def generate(provider, prompt, cancelled, **kwargs):
        started.set()
        release.wait(2)
        return 'OK'
    monkeypatch.setattr(local_ai_cli, 'generate', generate)
    d = LLMConfigDialog([{'name': 'First', 'cli': 'claude'}, {'name': 'Other', 'cli': 'claude'}])
    try:
        d.test_cli_btn.click()
        assert started.wait(1)
        pending = d._cli_test_cancel
        if edit == 'timeout':
            d.timeout_edit.selectAll()
            QTest.keyClicks(d.timeout_edit, '45')
        elif edit == 'model':
            QTest.keyClick(d.cli_model_combo, Qt.Key.Key_Down)
        else:
            d.config_list.setCurrentRow(1)
        assert pending.is_set()
        release.set()
        d._cli_test_finished.emit(pending, t('llm.cli_verified', name='claude'))
        app.processEvents()
        assert d.cli_status.text() == t('llm.cli_ready', name='claude')
        assert d.test_cli_btn.isEnabled()
    finally:
        release.set()
        d.reject()
        d.deleteLater()


def test_old_unsupported_effort_uses_displayed_default(app, monkeypatch):
    monkeypatch.setattr(local_ai_cli, 'model_choices', lambda cli: [])
    d = LLMConfigDialog([{'name': 'Example', 'cli': 'gemini',
                          'cli_options': {'gemini': {'model': 'sample', 'effort': 'high'}}}])
    try:
        assert not d.cli_effort.isVisibleTo(d)
        assert local_ai_cli.model_args('gemini', d.get_configs()[0]['cli_options']) == ['--model', 'sample']
    finally:
        d.reject()
        d.deleteLater()


@pytest.mark.skipif(os.name != "posix", reason="Unix executable discovery")
def test_interactive_native_cli_does_not_require_node(tmp_path, monkeypatch):
    tools = tmp_path / "Studio Tools"
    tools.mkdir()
    binary = tools / "codex"
    binary.symlink_to("/bin/echo")
    monkeypatch.setattr(local_ai_cli, "_search_path", lambda: str(tools))
    command = local_ai_cli.interactive_command(local_ai_cli.executable("codex"))
    assert subprocess.check_output([*command, "ready"]).strip() == b"ready"
