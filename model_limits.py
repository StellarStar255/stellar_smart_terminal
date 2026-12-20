"""Effective request budgets shared by the model editor and API workers."""
from urllib.parse import urlsplit

DEEPSEEK_HOST = 'api.deepseek.com'
MINIMAX_HOSTS = ('api.minimax.io', 'api.minimaxi.com')


def api_endpoint(url):
    endpoint = urlsplit((url or '').strip())
    if endpoint.scheme not in ('http', 'https') or not endpoint.hostname or endpoint.port == 0:
        raise ValueError('invalid API URL')
    return endpoint


def api_host(url):
    # The editor calls this while the URL is still being typed.
    try:
        return api_endpoint(url).hostname.rstrip('.')
    except ValueError:
        return ''


def completion_url(endpoint, *, fim=False):
    # Append to the path only. Gateways can require query parameters and
    # the configured URL can already point to the chat endpoint.
    if fim:
        path = '/beta/completions'
    else:
        path = endpoint.path.rstrip('/')
        if not path.endswith('/chat/completions'):
            path += '/chat/completions'
    return endpoint._replace(path=path, fragment='').geturl()


def _limit(configured, ceiling):
    if type(configured) is int and configured > 0:
        return min(configured, ceiling)
    return ceiling


def git_limit(host, model, configured):
    flash = host in MINIMAX_HOSTS and model.strip().lower() == 'minimax-m3.1-flash'
    return _limit(configured, 4096 if host == DEEPSEEK_HOST or flash else 1024)


def completion_limit(host, model, configured):
    if host == DEEPSEEK_HOST:
        ceiling = 256
    elif host in MINIMAX_HOSTS and 'm3' not in model.lower():
        ceiling = 1024
    else:
        ceiling = 120
    return _limit(configured, ceiling)


def token_summary(limit, usage=None):
    """Only accept numeric counters. Unknown usage is different from zero."""
    def count(value):
        return value if type(value) is int and 0 <= value < 10**12 else '-'

    if not isinstance(usage, dict):
        usage = {}
    details = usage.get('completion_tokens_details')
    reasoning = details.get('reasoning_tokens') if isinstance(details, dict) else None
    if reasoning is None:
        reasoning = usage.get('reasoning_tokens')
    return (f"max_tokens={count(limit)} completion_tokens={count(usage.get('completion_tokens'))} "
            f"reasoning_tokens={count(reasoning)}")
