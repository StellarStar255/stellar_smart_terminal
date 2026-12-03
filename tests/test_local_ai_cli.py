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
if 'WAIT_FOR_CANCEL' in prompt:
    time.sleep(30)
if 'FAIL_LOGIN' in prompt:
    sys.stderr.write('authentication failed: secret fixture text')
    sys.exit(1)
reply = ' + value' if '<|CURSOR|>' in prompt else 'docs: update catalog'
if provider == 'codex':
    assert 'read-only' in args and '--ephemeral' in args
    Path(args[args.index('-o') + 1]).write_text(reply)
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
