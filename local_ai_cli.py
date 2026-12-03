"""One-shot text generation using the user's installed CLI and login."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

from i18n import t

PROVIDERS = {'codex': 'Codex', 'agy': 'Antigravity', 'claude': 'Claude Code'}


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


def generate(provider, prompt, cancelled, timeout=90, proxy=None):
    binary = executable(provider)
    if not binary:
        raise RuntimeError(t('llm.cli_missing', name=provider))
    if cancelled():
        return ''
    with tempfile.TemporaryDirectory(prefix='stellar-ai-') as work:
        result_file = Path(work, 'reply.txt')
        if provider == 'codex':
            args = ['exec', '--ephemeral', '--skip-git-repo-check', '--sandbox', 'read-only',
                    '--disable', 'shell_tool', '--disable', 'hooks', '-c', 'mcp_servers={}',
                    '-o', 'reply.txt', '-']
        elif provider == 'claude':
            args = ['-p', '--tools', '', '--strict-mcp-config', '--disable-slash-commands',
                    '--no-session-persistence', '--permission-mode', 'dontAsk', '--output-format', 'text']
        else:
            args = ['--mode', 'plan', '--sandbox', '--disable-slash-commands', '--input-format',
                    'stream-json', '--output-format', 'stream-json']
            prompt = json.dumps({'event': 'user', 'message': {'content': prompt}}) + '\n'
        env = dict(os.environ, PATH=_search_path())
        if proxy:
            for name in ('https_proxy', 'http_proxy', 'HTTPS_PROXY', 'HTTP_PROXY'):
                env[name] = proxy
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
            # CLI diagnostics can echo the prompt. Show an actionable error without logging it.
            diagnostic = (err + out).lower()
            key = ('llm.cli_auth' if any(s in diagnostic for s in
                   (b'authenticat', b'401', b'log in', b'not eligible', b'eligibility'))
                   else 'llm.cli_failed')
            raise RuntimeError(t(key, name=provider))
        if provider == 'codex':
            return result_file.read_text(encoding='utf-8') if result_file.is_file() else ''
        output = out.decode('utf-8', errors='replace')
        if provider == 'agy':
            for line in reversed(output.splitlines()):
                event = json.loads(line)
                if event.get('event') == 'result':
                    result = event['result']
                    if result.get('status') == 'ERROR':
                        raise RuntimeError(t('llm.cli_failed', name=provider))
                    return result.get('response', '')
            raise RuntimeError(t('llm.cli_failed', name=provider))
        return output.rstrip('\r\n')
