"""One-shot text generation using the user's installed CLI and login."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
import proxy_settings
from proxy_settings import proxy_url

from i18n import t

PROVIDERS = {'codex': 'Codex', 'agy': 'Antigravity', 'claude': 'Claude Code', 'gemini': 'Gemini'}


EFFORTS = {
    'codex': ('low', 'medium', 'high', 'xhigh', 'max', 'ultra'),
    'claude': ('low', 'medium', 'high', 'xhigh', 'max'),
    'agy': ('low', 'medium', 'high', 'xhigh', 'max'),
}


_MODEL_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,199}')


def _catalog_ids(rows, key):
    return list(dict.fromkeys(row[key] for row in rows if isinstance(row, dict)
                              and isinstance(row.get(key), str) and _MODEL_ID.fullmatch(row[key])))


def model_choices(provider):
    """Read local CLI catalogs without sending a generation request."""
    if provider == 'claude':
        return ['sonnet', 'opus', 'haiku', 'fable']
    if provider == 'codex':
        cache = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'models_cache.json'
        try:
            catalog = json.loads(cache.read_bytes())
            rows = catalog.get('models') if isinstance(catalog, dict) else None
            if isinstance(rows, list):
                return _catalog_ids((row for row in rows if isinstance(row, dict) and row.get('visibility') == 'list'), 'slug')
        except (OSError, ValueError):
            pass
        return ['gpt-6.2-astra', 'gpt-6.2-sol']
    if provider == 'gemini':
        binary = executable(provider)
        if binary:
            try:
                with tempfile.TemporaryDirectory(prefix='stellar-models-') as cwd:
                    result = subprocess.run([binary, '--list-models', '--output-format', 'json'],
                                            cwd=cwd, env=dict(os.environ, PATH=_search_path()),
                                            stdin=subprocess.DEVNULL, capture_output=True, timeout=6,
                                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                rows = json.loads(result.stdout) if result.returncode == 0 else []
                if isinstance(rows, list):
                    return _catalog_ids(rows, 'modelId')
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
    return []


def cli_timeout(config):
    # Older profiles shared the API template's 30-second timeout.
    value = config.get('cli_timeout', config.get('timeout'))
    if 'cli_timeout' not in config and value == 30:
        value = None
    return value if isinstance(value, int) and value > 0 else 120


def model_args(provider, options):
    settings = (options or {}).get(provider, {})
    model = settings.get('model', '').strip()
    effort = settings.get('effort', '')
    args = []
    if model:
        # Model IDs are passed to native executables and Windows npm launchers.
        if not _MODEL_ID.fullmatch(model):
            raise ValueError(t('llm.cli_invalid_model'))
        args.extend(['--model', model])
    if effort:
        if effort not in EFFORTS.get(provider, ()):
            raise ValueError(t('llm.cli_effort'))
        if provider == 'codex':
            args.extend(['-c', f'model_reasoning_effort="{effort}"'])
        else:
            args.extend(['--effort', effort])
    return args


def _search_path():
    folders = [p for p in os.get_exec_path() if os.path.isabs(p)]
    folders.extend([str(Path.home() / '.local' / 'bin'), '/opt/homebrew/bin', '/usr/local/bin'])
    if os.name == 'nt' and os.getenv('APPDATA'):
        folders.append(os.path.join(os.environ['APPDATA'], 'npm'))
    return os.pathsep.join(dict.fromkeys(folders))


def executable(provider):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        return None
    return shutil.which(provider, path=_search_path())


def interactive_command(binary):
    """Use the CLI discovery path for the PTY child only, without shell evaluation."""
    if os.name != 'posix':
        return [binary]
    path = _search_path()
    # npm launchers use env to locate Node. Native executables need no Node.
    if not shutil.which('node', path=path):
        try:
            with open(binary, 'rb') as stream:
                header = stream.readline(256).split()
        except OSError:
            header = []
        if header == [b'#!/usr/bin/env', b'node']:
            raise FileNotFoundError('node')
    return ['/usr/bin/env', 'PATH=' + path, binary]


def _cli_failure(provider, diagnostic):
    # Diagnostics may echo prompts or credentials. Only surface the category.
    diagnostic = diagnostic.lower()
    if provider == 'gemini' and (b'set an auth method' in diagnostic or b'invalid auth method' in diagnostic):
        key = 'llm.gemini_auth'
    elif provider == 'agy' and (b'not currently available in your location' in diagnostic
                              or b'unsupported_location' in diagnostic):
        key = 'llm.agy_region'
    elif b'not currently available in your location' in diagnostic:
        key = 'llm.cli_region'
    elif provider == 'claude' and b'token has been revoked' in diagnostic:
        key = 'llm.cli_revoked'
    elif any(s in diagnostic for s in (b' eof', b'connection refused', b'connection reset',
                                        b'deadline exceeded', b'timed out', b'proxyconnect',
                                        b'proxy authentication required', b'econnrefused', b'econnreset')):
        key = 'llm.cli_network'
    elif provider in ('claude', 'codex') and (
        any(s in diagnostic for s in (b'not logged in', b'/login', b'codex login', b'not signed in',
                                      b'missing bearer', b'unauthorized', b'refresh token',
                                      b'authentication failed', b'please log in', b'please sign in'))
        or re.search(rb'\b401\b', diagnostic)
    ):
        command = 'claude auth login' if provider == 'claude' else 'codex login'
        return RuntimeError(t('llm.cli_login_required', name=provider, command=command))
    elif any(s in diagnostic for s in (b'authenticat', b'log in', b'not eligible')) or re.search(rb'\b401\b', diagnostic):
        key = 'llm.cli_auth'
    else:
        key = 'llm.cli_failed'
    return RuntimeError(t(key, name=provider))


def generate(provider, prompt, cancelled, timeout=90, proxy=None, options=None):
    binary = executable(provider)
    if not binary:
        raise RuntimeError(t('llm.cli_missing', name=provider))
    if cancelled():
        return ''
    with tempfile.TemporaryDirectory(prefix='stellar-ai-') as work:
        result_file = Path(work, 'reply.txt')
        if provider == 'codex':
            args = ['exec', '--json', '--ephemeral', '--skip-git-repo-check', '--sandbox', 'read-only',
                    '--disable', 'shell_tool', '--disable', 'hooks', '-c', 'mcp_servers={}',
                    '-o', 'reply.txt']
        elif provider == 'gemini':
            policy = Path(work, 'text-only.toml')
            policy.write_text('[[rule]]\ntoolName = "*"\ndecision = "deny"\npriority = 999\n', encoding='utf-8')
            args = ['--prompt', 'Respond to the input on stdin. Use no tools.', '--output-format', 'json',
                    '--skip-trust', '--admin-policy', str(policy), '--extensions', 'none', '--allowed-mcp-server-names', 'stellar-text-only-no-mcp']
        elif provider == 'claude':
            args = ['-p', '--tools', '', '--strict-mcp-config', '--disable-slash-commands',
                    '--no-session-persistence', '--permission-mode', 'dontAsk', '--output-format', 'text']
        else:
            args = ['--mode', 'plan', '--sandbox', '--disable-slash-commands', '--input-format',
                    'stream-json', '--output-format', 'stream-json']
            prompt = json.dumps({'event': 'user', 'message': {'content': prompt}}) + '\n'
        args.extend(model_args(provider, options))
        if provider == 'codex':
            args.append('-')
        env = dict(os.environ, PATH=_search_path())
        proxy_settings.apply_env(env, proxy_url(proxy) if proxy is not None else None)
        with tempfile.TemporaryFile() as stdin:
            stdin.write(prompt.encode('utf-8'))
            stdin.seek(0)
            process = subprocess.Popen(
                [binary, *args], cwd=work, env=env, stdin=stdin,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name != 'nt',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        with process as proc:
            deadline = time.monotonic() + timeout
            try:
                while not cancelled():
                    if time.monotonic() >= deadline:
                        raise RuntimeError(t('llm.cli_timeout', name=provider))
                    try:
                        out, err = proc.communicate(timeout=0.15)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                else:
                    return ''
            finally:
                if proc.poll() is None:
                    if os.name == 'nt':
                        subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                    else:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    proc.kill()
                    proc.communicate()
        if proc.returncode:
            raise _cli_failure(provider, err + out)
        if provider == 'codex':
            return result_file.read_text(encoding='utf-8') if result_file.is_file() else ''
        output = out.decode('utf-8', errors='replace')
        if provider == 'gemini':
            try:
                payload = json.loads(output)
            except ValueError:
                raise RuntimeError(t('llm.cli_failed', name=provider)) from None
            if isinstance(payload, dict):
                if payload.get('error'):
                    raise _cli_failure(provider, json.dumps(payload['error']).encode())
                response = payload.get('response')
                if isinstance(response, str) and response.strip():
                    return response
            raise RuntimeError(t('llm.cli_failed', name=provider))
        if provider == 'agy':
            for line in reversed(output.splitlines()):
                event = json.loads(line)
                if event.get('event') == 'result':
                    result = event['result']
                    if result.get('status') == 'ERROR':
                        raise _cli_failure(provider, str(result.get('error', '')).encode())
                    return result.get('response', '')
            raise RuntimeError(t('llm.cli_failed', name=provider))
        return output.rstrip('\r\n')
