"""Own one foreground OpenSSH process per independent forwarding rule."""

import atexit
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
import os
import shutil
import subprocess
import threading
import time

from i18n import t
import ssh_control


def is_supported():
    return os.name == 'nt' and bool(shutil.which('ssh.exe'))


def _command(host, executable):
    args = [executable, '-o', 'IgnoreUnknown=SessionType,ForkAfterAuthentication',
            '-N', '-T', '-o', 'SessionType=none',
            '-o', 'RemoteCommand=none', '-o', 'ControlMaster=no',
            '-o', 'ControlPath=none', '-o', 'ForkAfterAuthentication=no',
            '-o', 'ExitOnForwardFailure=yes', '-o', 'ClearAllForwardings=no',
            '-o', 'ConnectTimeout=12', '-o', 'ServerAliveInterval=15',
            '-o', 'ServerAliveCountMax=3']
    if not host.raw:
        args += ['-p', str(host.port)]
        if host.identity_file:
            args += ['-i', host.identity_file]
        if host.proxy_jump:
            args += ['-J', host.proxy_jump]
    return args


def _ready(log, kind):
    if kind == '-R':
        return 'remote forward success for:' in log and 'forwarding_success:' in log
    return ('Entering interactive session.' in log
            and 'Local forwarding listening on ' in log)


@dataclass
class _Tunnel:
    spec: dict
    process: subprocess.Popen | None = None
    state: str = 'starting'

    def finish(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        self.process = None


def _collect_log(stream, lines):
    # Drain stderr for the lifetime of the child without accumulating a log file.
    with stream:
        while line := stream.readline(4096):
            lines.append(line)


class TunnelManager:
    def __init__(self):
        self._tunnels = {}
        self._lock = threading.Lock()
        self._operations = {}
        self._closing = threading.Event()

    def rules(self, host):
        """Read-only snapshot. A socket owned by another program never counts."""
        with self._lock:
            return [(tunnel.spec.copy(), tunnel.state)
                    for (identity, _), tunnel in self._tunnels.items()
                    if identity == host.credential_key]

    def statuses(self, host, specs):
        states = {tuple(ssh_control.forward_args(spec)): state for spec, state in self.rules(host)}
        return ['invalid' if ssh_control.forward_rule_error(spec)
                else states.get(tuple(ssh_control.forward_args(spec)), 'stopped') for spec in specs]

    @contextmanager
    def _operation(self, key):
        # Serialize changes to the same rule without holding unrelated rules
        # behind an SSH login prompt. Retain the lock while any caller waits.
        with self._lock:
            lock, users = self._operations.get(key, (None, 0))
            if lock is None:
                lock = threading.Lock()
            self._operations[key] = (lock, users + 1)
        try:
            with lock:
                yield
        finally:
            with self._lock:
                _, users = self._operations[key]
                if users == 1:
                    self._operations.pop(key)
                else:
                    self._operations[key] = (lock, users - 1)

    def apply(self, host, spec, *, cancel=False, executable=None, interactive=True):
        rule = tuple(ssh_control.forward_args(spec))
        identity = host.credential_key
        key = (identity, rule)
        with self._operation(key):
            with self._lock:
                if self._closing.is_set():
                    return
                tunnel = self._tunnels.get(key)
                if tunnel is None and cancel:
                    return
                if tunnel is not None and not cancel and tunnel.process.poll() is None:
                    return
                if tunnel is None:
                    tunnel = _Tunnel(spec.copy())
                    self._tunnels[key] = tunnel
                else:
                    tunnel.state = 'stopping' if cancel else 'starting'
            if cancel:
                tunnel.finish()
                self._discard(key, tunnel)
                return
            try:
                tunnel.finish()
                self._start(tunnel, host, rule, executable, interactive)
                with self._lock:
                    tunnel.state = 'running'
                threading.Thread(target=self._watch, args=(key, tunnel, tunnel.process),
                                 name='ssh-tunnel', daemon=True).start()
            except BaseException:
                tunnel.finish()
                self._discard(key, tunnel)
                raise

    def _start(self, tunnel, host, rule, executable, interactive):
        executable = executable or shutil.which('ssh.exe' if os.name == 'nt' else 'ssh')
        if executable is None:
            raise RuntimeError(t('remote.fwd_unsupported'))
        args = _command(host, executable)
        target = ['--', ssh_control.ssh_target(host)]
        env = {**os.environ, 'LC_ALL': 'C'}
        hidden = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        effective = subprocess.run([*args, '-G', *target], env=env, capture_output=True,
                                   stdin=subprocess.DEVNULL, creationflags=hidden, timeout=15)
        if effective.returncode:
            raise RuntimeError(effective.stderr.decode('utf-8', 'replace').strip()[-600:])
        if any(line.partition(b' ')[0] in (b'localforward', b'remoteforward', b'dynamicforward')
               for line in effective.stdout.splitlines()):
            raise RuntimeError(t('remote.fwd_independent_configured'))
        for console in (False, True) if interactive and os.name == 'nt' else (False,):
            launch = {'creationflags': subprocess.CREATE_NEW_CONSOLE} if console else {
                'creationflags': hidden, 'stdin': subprocess.DEVNULL,
                'stdout': subprocess.DEVNULL}
            tunnel.process = subprocess.Popen([
                *args, '-o', f'BatchMode={"no" if console else "yes"}',
                '-v', *rule, *target], env=env, stderr=subprocess.PIPE, **launch)
            lines = deque(maxlen=128)
            reader = threading.Thread(target=_collect_log, args=(tunnel.process.stderr, lines),
                                      name='ssh-tunnel-log', daemon=True)
            reader.start()
            deadline = time.monotonic() + (120 if console else 20)
            while True:
                code = tunnel.process.poll()
                if code is not None:
                    reader.join(timeout=0.3)
                log = b''.join(lines.copy()).decode('utf-8', 'replace')
                if code is None and _ready(log, rule[0]):
                    return
                if code is not None or time.monotonic() >= deadline or self._closing.wait(0.05):
                    break
            if (not console and interactive and os.name == 'nt' and code is not None
                    and ('Permission denied (' in log or 'Host key verification failed.' in log
                         or ('Executing proxy command:' in log and 'Authenticated to ' not in log))):
                continue
            lines = [line for line in log.splitlines() if not line.startswith('debug')]
            detail = '\n'.join(lines[-4:])[:600]
            raise RuntimeError(t('remote.fwd_independent_failed', error=detail or code or ''))

    def _discard(self, key, tunnel):
        with self._lock:
            if self._tunnels.get(key) is tunnel:
                self._tunnels.pop(key)

    def _watch(self, key, tunnel, process):
        process.wait()
        with self._operation(key):
            if tunnel.process is process:
                tunnel.finish()
                self._discard(key, tunnel)

    def close(self):
        self._closing.set()
        with self._lock:
            tunnels = list(self._tunnels.items())
        for key, tunnel in tunnels:
            with self._operation(key):
                tunnel.finish()
                self._discard(key, tunnel)


tunnels = TunnelManager()
atexit.register(tunnels.close)
