"""Exercise API payloads using synthetic responses only."""
import os
from unittest.mock import Mock, patch

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from git_widget import _CommitMessageWorker


def git_request(config, response=None):
    if response is None:
        response = {'choices': [{'message': {'content': 'docs: update garden index'}}]}
    reply = Mock(status_code=200)
    reply.json.return_value = response
    worker = _CommitMessageWorker(config, '+sample change', 'en')
    errors, results = [], []
    worker.failed.connect(errors.append)
    worker.succeeded.connect(results.append)
    with patch('requests.post', return_value=reply) as post:
        worker.run()
    post.assert_called_once()
    return post.call_args.kwargs['json'], errors, results


@pytest.mark.parametrize('base,official', [
    ('https://api.deepseek.com/v1', True),
    ('https://API.DeepSeek.com./chat/completions', True),
    ('https://api.deepseek.com.example.invalid/v1', False),
    ('https://gateway.example.invalid/deepseek', False),
])
def test_deepseek_git_thinking(base, official):
    payload, errors, results = git_request({'api_base': base, 'model': 'deepseek-v4-flash'})
    assert not errors and results
    assert payload.get('thinking') == ({'type': 'disabled'} if official else None)


@pytest.mark.parametrize('model', ['deepseek-v4-pro', 'deepseek-v4-flash', 'deepseek-flash'])
@pytest.mark.parametrize('limit,expected', [(None, 4096), (1, 1), (800, 800), (4096, 4096), (8192, 4096)])
def test_git_budgets(model, limit, expected):
    config = {'api_base': 'https://api.deepseek.com/v1', 'model': model, 'max_tokens': limit}
    payload, errors, results = git_request(config)
    assert results and not errors
    assert payload['max_tokens'] == expected
    assert payload['thinking'] == {'type': 'disabled'}


@pytest.mark.parametrize('host,model,limit,expected', [
    ('api.minimax.io', 'MiniMax-M3', 4096, 1024),
    ('api.minimaxi.com', 'MiniMax-M3.1-Flash', 8192, 4096),
    ('api.minimax.io', 'MiniMax-M3.1-Flash', 450, 450),
    ('gateway.example.invalid', 'deepseek-v4-pro', 4096, 1024),
])
def test_other_git_budgets(host, model, limit, expected):
    payload, errors, results = git_request({'api_base': 'https://' + host, 'model': model, 'max_tokens': limit})
    assert results and not errors
    assert payload.get('max_tokens', payload.get('max_completion_tokens')) == expected
    assert ('max_tokens' in payload) != ('max_completion_tokens' in payload)


def completion_request(config, lines=None):
    from ai_completion import CompletionWorker
    reply = Mock(status_code=200)
    reply.iter_lines.return_value = lines or ['data: {"choices":[{"text":"leaf"}]}', 'data: [DONE]']
    worker = CompletionWorker(config, 'plant(', ')', 'python', 1)
    result = []
    worker.done.connect(lambda _, value: result.append(value))
    with patch('requests.post', return_value=reply) as post:
        worker.run()
    post.assert_called_once()
    assert result == ['leaf']
    reply.close.assert_called_once()
    return post.call_args.args[0], post.call_args.kwargs['json']


@pytest.mark.parametrize('host,model,configured,expected', [
    ('api.deepseek.com', 'deepseek-v4-flash', 4096, 256),
    ('api.deepseek.com', 'deepseek-v4-pro', 64, 64),
    ('api.deepseek.com', 'deepseek-flash', 8192, 256),
    ('api.minimax.io', 'MiniMax-M3', 4096, 120),
    ('api.minimaxi.com', 'MiniMax-M2', 4096, 1024),
    ('gateway.example.invalid/deepseek', 'deepseek-flash', 4096, 120),
])
def test_completion_budget_and_route(host, model, configured, expected):
    url, payload = completion_request({'api_base': 'https://' + host + '/v1', 'model': model,
                                       'max_tokens': configured})
    assert payload['max_tokens'] == expected
    assert url.endswith('/beta/completions' if host == 'api.deepseek.com' else '/chat/completions')


@pytest.fixture(scope='session')
def model_app():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_displayed_limits_follow_api_and_edits(model_app):
    from dialogs import LLMConfigDialog
    from i18n import get_language, set_language, SUPPORTED_LANGUAGES, t

    previous = get_language()
    try:
        for language in SUPPORTED_LANGUAGES:
            set_language(language)
            d = LLMConfigDialog([{'name': 'Garden', 'api_base': 'https://api.deepseek.com/v1',
                                  'model': 'deepseek-flash', 'max_tokens': 8192},
                                 {'name': 'Forest', 'cli': 'codex'}])
            d.show()
            d.adv_toggle.click()
            model_app.processEvents()
            assert d.token_limits.isVisible()
            assert d.token_limits.text() == t('llm.token_limits', git=4096, completion=256)
            assert d.token_limits.height() >= d.token_limits.heightForWidth(d.token_limits.width())
            d.max_tokens_edit.setText('80')
            assert d.token_limits.text() == t('llm.token_limits', git=80, completion=80)
            d.max_tokens_edit.setText('-1')
            assert d.token_limits.text() == t('llm.positive_integer')
            d.max_tokens_edit.clear()
            d.api_base_edit.setText('https://[')
            d.api_base_edit.setText('https://api.minimax.io/v1')
            d.model_edit.setText('MiniMax-M3')
            assert d.token_limits.text() == t('llm.token_limits', git=1024, completion=120)
            d.model_edit.setText('MiniMax-M3.1-Flash')
            assert d.token_limits.text() == t('llm.token_limits', git=4096, completion=120)
            d.config_list.setCurrentRow(1)
            assert not d.token_limits.isVisible()
            d.config_list.setCurrentRow(0)
            assert d.token_limits.isVisible()
            d.reject()
            d.deleteLater()
    finally:
        set_language(previous)


@pytest.mark.parametrize('finish', ['stop', 'length'])
def test_git_usage_does_not_log_content_or_secrets(caplog, finish):
    caplog.set_level('INFO', logger='git_widget')
    _, errors, results = git_request(
        {'api_base': 'https://api.deepseek.com/v1', 'model': 'deepseek-flash', 'api_key': 'sample-key'},
        {'choices': [{'message': {'content': 'private message'}, 'finish_reason': finish}],
         'usage': {'completion_tokens': 754, 'completion_tokens_details': {'reasoning_tokens': 620}}})
    assert bool(errors) == (finish == 'length')
    assert bool(results) == (finish == 'stop')
    assert 'max_tokens=4096 completion_tokens=754 reasoning_tokens=620' in caplog.text
    for secret in ['sample-key', 'private message', 'sample change']:
        assert secret not in caplog.text


@pytest.mark.parametrize('lines', [
    ['data: {"choices":[{"text":"leaf"}],"usage":null}',
     'data: {"choices":[],"usage":{"completion_tokens":1,"completion_tokens_details":{"reasoning_tokens":0}}}',
     'data: [DONE]'],
    ['{"choices":[{"text":"leaf"}],"usage":{"completion_tokens":1,"reasoning_tokens":0}}'],
])
def test_completion_usage_including_final_empty_chunk(caplog, lines):
    caplog.set_level('INFO', logger='ai_completion')
    _, payload = completion_request({'api_base': 'https://api.deepseek.com/v1', 'model': 'deepseek-flash'}, lines)
    assert payload['stream_options'] == {'include_usage': True}
    assert 'max_tokens=256 completion_tokens=1 reasoning_tokens=0' in caplog.text
    assert 'leaf' not in caplog.text and 'plant(' not in caplog.text


def test_unknown_or_malformed_usage_is_not_zero_or_provider_text(caplog):
    caplog.set_level('INFO', logger='git_widget')
    for usage in (None, 'sample-secret', {'completion_tokens': 'sample-secret',
                                         'completion_tokens_details': {'reasoning_tokens': -1}}):
        _, _, results = git_request({'api_base': 'https://api.deepseek.com'},
                                    {'choices': [{'message': {'content': 'fix: garden'}}], 'usage': usage})
        assert results
    assert caplog.text.count('max_tokens=4096 completion_tokens=- reasoning_tokens=-') == 3
    assert 'sample-secret' not in caplog.text
