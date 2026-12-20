"""Shared proxy address book. Active choices belong to workspace windows."""
import re
from urllib.parse import urlsplit

from PyQt6.QtCore import QCoreApplication, QObject, pyqtSignal

import app_config
from i18n import t


class _Events(QObject):
    replaced = pyqtSignal(str, str)


def events():
    app = QCoreApplication.instance()
    if not hasattr(app, '_proxy_events'):
        app._proxy_events = _Events(app)
    return app._proxy_events


_FULLWIDTH = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)} | {0x3000: 0x20}


def proxy_url(value):
    value = (value or '').strip().translate(_FULLWIDTH).strip()
    if not value:
        return ''
    if re.fullmatch(r'[0-9]+', value):
        value = '127.0.0.1:' + value
    if '://' not in value:
        value = 'http://' + value
    try:
        address = urlsplit(value)
        if address.hostname and not any(c.isspace() for c in address.netloc) and address.port != 0:
            return value
    except ValueError:
        pass
    raise ValueError(t('llm.proxy_invalid'))


def saved_url(value):
    try:
        return proxy_url(value) if isinstance(value, str) else ''
    except ValueError:
        return ''


def history(config=None):
    cfg = app_config.read_config() if config is None else config
    values = list(cfg.get('git_proxies') or [])
    values.append(cfg.get('git_proxy'))
    values.extend(p.get('proxy') for p in cfg.get('llm_configs', []) if isinstance(p, dict))
    return list(dict.fromkeys(url for value in values if (url := saved_url(value))))


def add_to_history(cfg, url):
    if not url:
        return False
    items = history(cfg)
    if url not in items:
        items.append(url)
    return app_config.merge_patch(cfg, {'git_proxies': items})


def remember(url):
    if not url:
        return True
    return app_config.update_config_with(lambda cfg: add_to_history(cfg, url), description='remember proxy')


def replace(old, new):
    def change(cfg):
        values = [new if p == old else p for p in history(cfg)]
        cfg['git_proxies'] = list(dict.fromkeys(p for p in values if p))
        if saved_url(cfg.get('git_proxy')) == old:
            cfg['git_proxy'] = new
        for profile in cfg.get('llm_configs', []):
            if isinstance(profile, dict) and saved_url(profile.get('proxy')) == old:
                profile['proxy'] = new
        for key in ('workspace_snapshot', 'update_restore_windows'):
            for window in (cfg.get(key) or {}).get('windows', []):
                if isinstance(window, dict) and window.get('window_proxy') == old:
                    window['window_proxy'] = new

    if app_config.update_config_with(change, description='edit shared proxy'):
        events().replaced.emit(old, new)
        return True
    return False


def request_proxy(cfg):
    return '' if cfg.get('_direct_proxy') else (cfg.get('proxy') or None)


def http_proxies(cfg):
    value = request_proxy(cfg)
    if value is None:
        return None
    if not value:
        return {'http': '', 'https': '', 'all': '', 'no_proxy': '*'}
    url = proxy_url(value)
    return {'http': url, 'https': url}


def apply_env(env, url):
    if url is None:
        return
    for key in ('https_proxy', 'http_proxy', 'all_proxy'):
        for name in (key, key.upper()):
            if url:
                env[name] = url
            else:
                env.pop(name, None)
    # An inherited wildcard would silently bypass an explicitly selected proxy.
    env['no_proxy'] = env['NO_PROXY'] = 'localhost,127.0.0.1,::1' if url else '*'
