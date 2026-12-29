"""Per-pane recovery for SSH sessions started by Remote Explorer."""
import copy
import json
import os
import re
import shlex
import time
import uuid

from PyQt6.QtCore import QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import QFrame, QGridLayout, QLabel, QPushButton

import app_config
from i18n import t
from ssh_session import ssh_terminal_args
from terminal_backend import remote_env_export_prefix
from utils import strip_ansi

_KEY = "remote_terminal_recovery"
_DELAYS = (2, 5, 10, 20, 30)
# Some ConPTY versions consume unknown OSC sequences. Use a short printable
# acknowledgement there so a successful login never leaves input disabled.
_READY = b"[SSH OK]" if os.name == "nt" else b"\x1b]777;stellar-ssh-ready\x07"
_MISSING = b"STELLAR_TMUX_UNAVAILABLE"
# Require BOTH an OpenSSH failure exit and a transport diagnostic. In particular,
# exit 255 alone may be a remote shell exit, an auth error or a bad config.
_NETWORK = re.compile(
    rb"closed by remote host|connection (?:reset|refused|timed out|aborted|closed by )"
    rb"|broken pipe|network is (?:unreachable|down)|no route to host|host is down"
    rb"|timeout, server .* not responding|connection to .* timed out|operation timed out"
    rb"|temporary failure in name resolution|software caused connection abort", re.I)
_PERMANENT = re.compile(
    rb"permission denied|authentication failed|too many authentication failures"
    rb"|host key verification failed|remote host identification has changed"
    rb"|bad configuration option|bad owner or permissions|no matching .* found", re.I)


def _key(host):
    return json.dumps(host.credential_key, ensure_ascii=False)


def preferences(host):
    records = app_config.read_config().get(_KEY)
    record = records.get(_key(host)) if isinstance(records, dict) else None
    record = record if isinstance(record, dict) else {}
    return record.get("auto", True) is True, record.get("tmux") is True


def save_preferences(host, auto, tmux):
    def update(cfg):
        records = cfg.get(_KEY)
        if not isinstance(records, dict):
            records = cfg[_KEY] = {}
        records[_key(host)] = dict(auto=auto, tmux=tmux)
    return app_config.update_config_with(update, description=_KEY)


def move_preferences(before, after=None):
    def update(cfg):
        records = cfg.get(_KEY)
        if not isinstance(records, dict) or _key(before) not in records:
            return False
        record = records.pop(_key(before))
        if after is not None:
            records[_key(after)] = record
    return app_config.update_config_with(update, description=_KEY)


def command(host, directory, session, attach, automatic):
    # Direct argv on both PTY and ConPTY. No local shell remains under SSH.
    args = ssh_terminal_args(host, directory)
    if automatic:
        args[1:1] = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ConnectionAttempts=1']
    ready = "echo '[SSH OK]'; " if os.name == "nt" else r"printf '\033]777;stellar-ssh-ready\007'; "
    if not session:
        args[-1] = ready + args[-1]
        return args
    name = shlex.quote(session)
    check = 'command -v tmux >/dev/null 2>&1 || { echo STELLAR_TMUX_UNAVAILABLE; exit 127; }; '
    # tmux sets the client tty to raw mode on attach and may flush pending
    # input. Only acknowledge once the client owns the tty, including reattach.
    acknowledge = shlex.quote(ready.rstrip('; ') + ' > "#{client_tty}"')
    if attach:
        # Never silently replace a lost session with a fresh shell.
        # Quote the leading '=' too. Otherwise zsh expands it as a program path.
        args[-1] = check + f'exec tmux attach-session -d -t "="{name}'
    else:
        cwd = f'cd {shlex.quote(directory)} || exit 1; ' if directory else ''
        shell = shlex.quote(remote_env_export_prefix() + 'exec ${SHELL:-/bin/bash} -l')
        args[-1] = (check + cwd +
                    f'exec tmux new-session -A -D -s {name} -c "$PWD" {shell}')
    args[-1] += r' \; run-shell ' + acknowledge
    return args


class SSHRecovery(QFrame):
    """Owned by the terminal, including when its tab moves to another window."""
    ready = pyqtSignal(object)

    def __init__(self, term, host, directory, auto, tmux):
        super().__init__(term)
        self.hide()
        self.term = term
        self.host = copy.deepcopy(host)
        self.directory = directory
        self.auto = auto
        self.session = 'stellar-' + uuid.uuid4().hex[:20] if tmux else None
        self.attach = False
        self.attempt = 0
        self.tail = b''
        self.connected = False
        self.control_path = None
        self.master_exit = None
        self.block_input = False
        self.message = ''
        self.deadline = None
        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._tick)
        self.ready.connect(self._connected)
        self.watchdog = QTimer(self)
        self.watchdog.setSingleShot(True)
        self.watchdog.timeout.connect(self._timed_out)
        self.setObjectName('sshRecovery')
        self.setStyleSheet('#sshRecovery { background: #253047; border-radius: 6px; }'
                           '#sshRecovery QLabel { color: #f1f5f9; background: transparent; }'
                           '#sshRecovery QPushButton { color: white; background: #40516c;'
                           ' padding: 4px 8px; border: none; border-radius: 4px; }'
                           '#sshRecovery QPushButton:hover { background: #0369a1; }')
        layout = QGridLayout(self)
        self.label = QLabel(self)
        self.label.setWordWrap(True)
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setMinimumWidth(1)
        self.retry = QPushButton(self)
        self.cancel = QPushButton(self)
        layout.addWidget(self.label, 0, 0, 1, 2)
        layout.addWidget(self.retry, 1, 0)
        layout.addWidget(self.cancel, 1, 1)
        self.retry.clicked.connect(self._manual)
        self.cancel.clicked.connect(self._cancel)

    def launch(self, automatic=False):
        term = self.term
        if term._cleaned_up or term.is_running() or term.is_starting():
            return
        self.timer.stop()
        self.deadline = None
        self.tail = b''
        self.connected = False
        self.block_input = automatic
        self.hide()
        self.message = ''
        args = command(self.host, self.directory, self.session, self.attach, automatic)
        self.control_path = next((arg.partition('=')[2] for arg in args
                                  if arg.startswith('ControlPath=')), None)
        self.master_exit = None
        if self.control_path:
            from ssh_control import master_exit_marker
            self.master_exit = master_exit_marker(self.control_path)
        if automatic:
            self._show('connecting')
            self.watchdog.start(30000)
        term.start_process(args, cwd=os.path.expanduser('~'), ssh_recovery=self)

    def observe(self, data, token):
        # Called on the reader thread. Do not access UI objects here.
        if not self.connected and _READY in (self.tail[-len(_READY):] + data):
            self.connected = True
            self.ready.emit(token)
        self.tail = (self.tail + data[-2048:])[-2048:]

    def _timed_out(self):
        if self.term._ssh_recovery is self and not self.connected:
            self.term.stop_process(keep_recovery=True)
            self._show('review')
            self.term.process_start_changed.emit()

    def _connected(self, token):
        if (self.term._ssh_recovery is not self or token is not self.term._process_start_token
                or self.deadline is not None):
            return
        self.watchdog.stop()
        self.message = ''
        self.attempt = 0
        self.attach = bool(self.session)
        self.term._pending_ssh_password = None
        self.block_input = False
        self.hide()
        self.term._sync_process_input()
        self.term.process_start_changed.emit()

    def finished(self, status):
        self.watchdog.stop()
        self.block_input = True
        tail, self.tail = self.tail, b''
        if self.session and not self.connected and status == 127 and _MISSING in tail:
            self._show('missing')
        # Win32 OpenSSH exits with DWORD(-1) for a broken connection.
        # The Qt int signal delivers that as -1, POSIX exposes its low byte.
        elif status == 255 or (os.name == 'nt' and status in (-1, 0xffffffff)):
            # OpenSSH may append a neutral close notice after its diagnostic.
            # Ignore earlier remote program output, even when it mentions a network error.
            # ConPTY can append cursor/colour resets after the last message.
            # Normalize CR CR LF and strip controls before picking the last line.
            plain = strip_ansi(tail.decode('utf-8', 'replace').replace('\r', '\n')).encode()
            lines = [line.strip() for line in plain.splitlines() if line.strip()]
            # Only the master prints the timeout. Its clients get just a close
            # notice, often appended directly to a prompt without a newline.
            # A remote shell can also exit 255 while its master is still live.
            if lines and re.search(rb'Shared connection to .+ closed\.$', lines[-1]):
                if self.master_exit is not None and self.master_exit.is_set():
                    self.dispose()
                    return False
                network_failure = (self.connected and self.control_path is not None
                                   and not os.path.exists(self.control_path))
            else:
                if lines and re.fullmatch(rb'[Cc]onnection to .+ closed\.', lines[-1]):
                    lines.pop()
                network_failure = lines and _NETWORK.search(lines[-1])
            if not network_failure or (not self.connected and _PERMANENT.search(tail)):
                self._show('review')
            elif self.auto and self.attempt < len(_DELAYS):
                self.deadline = time.monotonic() + _DELAYS[self.attempt]
                self.attempt += 1
                self._show('retry')
                self.timer.start()
            else:
                self._show('offline')
        elif self.session and status != 0:
            self._show('review')
        else:
            self.dispose()
            return False
        self.term.process_start_changed.emit()
        return True

    def _show(self, message):
        self.message = message
        self.apply_language()
        self.show()
        self.raise_()

    def apply_language(self):
        if not self.message:
            return
        seconds = max(0, int(self.deadline - time.monotonic() + .999)) if self.deadline else 0
        label = t('recovery.' + self.message, seconds=seconds, attempt=self.attempt)
        if self.session and self.attach:
            label += '\ntmux: ' + self.session
        if self.label.text() != label:
            self.label.setText(label)
        self.retry.setVisible(self.message != 'connecting')
        self.retry.setText(t('recovery.plain' if self.message == 'missing' else 'remote.reconnect'))
        self.cancel.setText(t('remote.add_host_cancel'))
        self.reposition()

    def reposition(self):
        width = min(420, max(100, self.term.width() - 24))
        height = max(self.sizeHint().height(), self.layout().heightForWidth(width))
        self.setGeometry(max(0, (self.term.width() - width) // 2),
                         max(0, (self.term.height() - height) // 2), width, height)

    def _tick(self):
        if self.term._ssh_recovery is not self or self.deadline is None:
            self.timer.stop()
        elif time.monotonic() >= self.deadline:
            self.launch(automatic=True)
        else:
            self.apply_language()

    def _manual(self):
        if self.term._ssh_recovery is not self:
            return
        if self.message == 'missing':
            self.session = None
            self.attach = False
        self.attempt = 0
        self.launch()
        self.term.setFocus()

    def _cancel(self):
        if self.term._ssh_recovery is self:
            self.term.stop_process()
            self.term.session_ended.emit()

    def dispose(self):
        self.timer.stop()
        self.watchdog.stop()
        self.hide()
        self.term._ssh_recovery = None
        self.deleteLater()
