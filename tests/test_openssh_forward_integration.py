"""Real OpenSSH, isolated keys/config, loopback-only servers; opt in explicitly.

STELLAR_SSH_INTEGRATION=1 python -m pytest tests/test_openssh_forward_integration.py -v
No user SSH configuration, authorized_keys, or existing masters are modified.
"""
import getpass
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time

import pytest

import ssh_control
import forward_diagnostics
import independent_forward
from ssh_session import HostConfig

pytestmark = pytest.mark.skipif(
    os.environ.get('STELLAR_SSH_INTEGRATION') != '1' or os.name == 'nt',
    reason='Set STELLAR_SSH_INTEGRATION=1 on a POSIX host with ssh/sshd/ssh-keygen')


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def receive(sock, count):
    result = b''
    while len(result) < count:
        chunk = sock.recv(count - len(result))
        assert chunk, 'unexpected EOF'
        result += chunk
    return result


def socks_connect(port, target_port):
    sock = socket.create_connection(('127.0.0.1', port), timeout=3)
    try:
        sock.sendall(b'\x05\x01\x00')
        assert receive(sock, 2) == b'\x05\x00'
        sock.sendall(b'\x05\x01\x00\x01' + socket.inet_aton('127.0.0.1')
                     + struct.pack('!H', target_port))
        header = receive(sock, 4)
        assert header[:3] == b'\x05\x00\x00', header
        size = {1: 4, 4: 16}.get(header[3])
        if header[3] == 3:
            size = receive(sock, 1)[0]
        assert size is not None
        receive(sock, size + 2)
        return sock
    except BaseException:
        sock.close()
        raise


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(3)
        try:
            data = self.request.recv(128)
            if data:
                self.request.sendall(data)
                self.request.shutdown(socket.SHUT_WR)
        except (OSError, TimeoutError):
            # Status probes can connect without sending application data.
            return


class EchoServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalSSH:
    def __init__(self, directory, ssh, port, target_port):
        self.directory = directory
        self.ssh = ssh
        self.target_port = target_port
        self.cfg = HostConfig(alias='isolated-forward-test', hostname='127.0.0.1',
                              user=getpass.getuser(), port=port)
        self.master = None
        self.master_log = None

    def start(self):
        self.master_log = open(self.directory / 'master.log', 'ab')
        self.master = subprocess.Popen([
            self.ssh, '-F', os.devnull, '-M', '-N', '-S', ssh_control.control_path_for(self.cfg),
            '-p', str(self.cfg.port), '-i', str(self.directory / 'client_key'),
            '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes', '-o', 'ControlPersist=no',
            '-o', 'StrictHostKeyChecking=no', '-o', f'UserKnownHostsFile={self.directory / "known_hosts"}',
            '-o', 'ConnectTimeout=3', ssh_control.ssh_target(self.cfg)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self.master_log)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if ssh_control.master_pid(self.cfg):
                return
            if self.master.poll() is not None:
                break
            time.sleep(0.03)
        raise AssertionError((self.directory / 'master.log').read_text())

    def stop(self):
        if self.master is not None:
            self.master.terminate()  # This Popen is exclusively owned by the test.
            try:
                self.master.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.master.kill()
                self.master.wait(timeout=3)
            self.master = None
        if self.master_log is not None:
            self.master_log.close()
            self.master_log = None

    def rule(self, kind='L'):
        return dict(type=kind, bind_host='127.0.0.1', bind_port=str(free_port()),
                    dest_host='127.0.0.1', dest_port=str(self.target_port))


@pytest.fixture(scope='module')
def local_ssh(request):
    ssh = shutil.which('ssh')
    sshd = shutil.which('sshd') or ('/usr/sbin/sshd' if Path('/usr/sbin/sshd').exists() else None)
    keygen = shutil.which('ssh-keygen')
    assert ssh and sshd and keygen, 'Integration mode requires ssh, sshd, ssh-keygen'
    with tempfile.TemporaryDirectory(prefix='st-ssh-', dir='/tmp') as temporary, \
         pytest.MonkeyPatch.context() as patcher, EchoServer(('127.0.0.1', 0), Echo) as echo:
        directory = Path(temporary)
        thread = threading.Thread(target=echo.serve_forever, daemon=True)
        thread.start()
        for key in ('host_key', 'client_key'):
            subprocess.run([keygen, '-q', '-t', 'ed25519', '-N', '', '-f', str(directory / key)],
                           check=True, capture_output=True, timeout=10)
        port = free_port()
        configuration = directory / 'sshd_config'
        configuration.write_text('\n'.join([
            f'Port {port}', 'ListenAddress 127.0.0.1', f'HostKey {directory / "host_key"}',
            f'AuthorizedKeysFile {directory / "client_key.pub"}', f'PidFile {directory / "sshd.pid"}',
            'StrictModes no', 'PasswordAuthentication no', 'KbdInteractiveAuthentication no',
            'UsePAM no', 'PubkeyAuthentication yes', 'AllowTcpForwarding yes',
            'Subsystem sftp internal-sftp',
            f'MaxSessions {getattr(request, "param", 10)}',
            'PermitRootLogin prohibit-password', 'LogLevel VERBOSE',
        ]) + '\n')
        # All SSH calls remain real, but are insulated from ~/.ssh/config.
        bindir = directory / 'bin'
        bindir.mkdir()
        wrapper = bindir / 'ssh'
        wrapper.write_text('#!/bin/sh\nexec ' + shlex.quote(ssh) + ' -F /dev/null "$@"\n')
        wrapper.chmod(0o700)
        patcher.setenv('PATH', str(bindir) + os.pathsep + os.environ.get('PATH', ''))
        patcher.setattr(ssh_control, '_ctl_dir', lambda: str(directory))
        with open(directory / 'sshd.log', 'wb') as log:
            daemon = subprocess.Popen([sshd, '-D', '-e', '-f', str(configuration)],
                                      stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            harness = LocalSSH(directory, ssh, port, echo.server_address[1])
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if daemon.poll() is not None:
                        pytest.fail((directory / 'sshd.log').read_text())
                    try:
                        with socket.create_connection(('127.0.0.1', port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.03)
                harness.start()
                yield harness
            finally:
                harness.stop()
                daemon.terminate()
                try:
                    daemon.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    daemon.kill()
                    daemon.wait(timeout=3)
                echo.shutdown()
                thread.join(timeout=3)


@pytest.mark.parametrize('kind', ['L', 'R', 'D'])
def test_independent_forward_traffic_and_ownership(local_ssh, monkeypatch, kind):
    harness = local_ssh
    command = independent_forward._command
    monkeypatch.setattr(independent_forward, '_command', lambda host, executable: [
        *command(host, executable), '-o', 'StrictHostKeyChecking=no',
        '-o', f'UserKnownHostsFile={harness.directory / "known_hosts"}',
        '-i', str(harness.directory / 'client_key'), '-o', 'IdentitiesOnly=yes'])
    manager = independent_forward.TunnelManager()
    spec = harness.rule(kind)
    try:
        manager.apply(harness.cfg, spec, interactive=False)
        manager.apply(harness.cfg, spec, interactive=False)
        assert manager.statuses(harness.cfg, [spec]) == ['running']
        connect = (socks_connect(int(spec['bind_port']), harness.target_port) if kind == 'D' else
                   socket.create_connection(('127.0.0.1', int(spec['bind_port'])), timeout=3))
        with connect as stream:
            stream.sendall(b'payload')
            assert receive(stream, 7) == b'payload'
        manager.apply(harness.cfg, spec, cancel=True)
        assert manager.statuses(harness.cfg, [spec]) == ['stopped']
        assert ssh_control.master_pid(harness.cfg)
    finally:
        manager.close()


def test_real_discovery_uses_existing_master(local_ssh):
    harness = local_ssh
    listeners = forward_diagnostics.discover_listeners(
        lambda command, timeout: forward_diagnostics.master_inspect(harness.cfg, command, timeout))
    assert ('127.0.0.1', harness.target_port) in listeners


def test_real_socks_probe_accepts_bracketed_ipv6(local_ssh):
    class IPv6EchoServer(EchoServer):
        address_family = socket.AF_INET6

    try:
        service = IPv6EchoServer(('::1', 0), Echo)
    except OSError as exc:
        pytest.skip(f'IPv6 loopback unavailable: {exc}')
    spec = local_ssh.rule('D')
    with service:
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            ssh_control.forward_apply(local_ssh.cfg, spec)
            result = forward_diagnostics.check_forward(
                local_ssh.cfg, spec, target=f'[::1]:{service.server_address[1]}')
            assert result.listener.status == 'ok'
            assert result.target.status == 'ok', result.target.detail
        finally:
            ssh_control.forward_apply(local_ssh.cfg, spec, cancel=True)
            service.shutdown()
            thread.join(timeout=3)


def test_pending_tunnel_start_does_not_block_stopping_another_rule(local_ssh, monkeypatch):
    harness = local_ssh
    command = independent_forward._command
    monkeypatch.setattr(independent_forward, '_command', lambda host, executable: [
        *command(host, executable), '-o', 'StrictHostKeyChecking=no',
        '-o', f'UserKnownHostsFile={harness.directory / "known_hosts"}',
        '-i', str(harness.directory / 'client_key'), '-o', 'IdentitiesOnly=yes'])
    manager = independent_forward.TunnelManager()
    running, pending = harness.rule(), harness.rule('D')
    waiting = threading.Event()
    authenticated = threading.Event()
    start = manager._start

    def slow_auth(tunnel, host, rule, executable, interactive):
        if rule[0] == '-D':
            waiting.set()
            assert authenticated.wait(5)
        start(tunnel, host, rule, executable, interactive)

    monkeypatch.setattr(manager, '_start', slow_auth)
    manager.apply(harness.cfg, running, interactive=False)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            startup = pool.submit(manager.apply, harness.cfg, pending, interactive=False)
            try:
                assert waiting.wait(3)
                stop = pool.submit(manager.apply, harness.cfg, running, cancel=True)
                stop.result(timeout=2)
                assert manager.statuses(harness.cfg, [running, pending]) == ['stopped', 'starting']
            finally:
                authenticated.set()
            startup.result(timeout=6)
        assert manager.statuses(harness.cfg, [running, pending]) == ['stopped', 'running']
    finally:
        manager.close()


@pytest.mark.parametrize('kind', ['L', 'R', 'D'])
def test_real_forward_traffic_and_idempotent_stop(local_ssh, kind):
    h = local_ssh
    spec = h.rule(kind)
    ssh_control.forward_apply(h.cfg, spec)
    try:
        assert ssh_control.forward_statuses(h.cfg, [spec]) == ['running']
        connect = (socks_connect(int(spec['bind_port']), h.target_port) if kind == 'D' else
                   socket.create_connection(('127.0.0.1', int(spec['bind_port'])), timeout=3))
        with connect as stream:
            stream.sendall(b'real forwarded payload')
            assert receive(stream, 22) == b'real forwarded payload'
            assert stream.recv(1) == b''
    finally:
        ssh_control.forward_apply(h.cfg, spec, cancel=True)
    ssh_control.forward_apply(h.cfg, spec, cancel=True)
    assert ssh_control.forward_statuses(h.cfg, [spec]) == ['stopped']


def test_real_immediate_restart_after_traffic(local_ssh):
    h = local_ssh
    spec = h.rule()
    for _ in range(8):
        ssh_control.forward_apply(h.cfg, spec)
        try:
            with socket.create_connection(('127.0.0.1', int(spec['bind_port'])), timeout=3) as stream:
                stream.sendall(b'ping')
                assert receive(stream, 4) == b'ping'
                assert stream.recv(1) == b''
        finally:
            ssh_control.forward_apply(h.cfg, spec, cancel=True)


def test_fresh_application_process_recovers_and_stops_existing_rule(local_ssh):
    h = local_ssh
    spec = h.rule()
    ssh_control.forward_apply(h.cfg, spec)
    program = '''import json, sys, ssh_control
from ssh_session import HostConfig
directory, config, spec = sys.argv[1:]
ssh_control._ctl_dir = lambda: directory
host = HostConfig(**json.loads(config))
rule = json.loads(spec)
assert ssh_control.forward_statuses(host, [rule]) == ['running']
ssh_control.forward_apply(host, rule, cancel=True)
assert ssh_control.forward_statuses(host, [rule]) == ['stopped']
'''
    try:
        subprocess.run([sys.executable, '-c', program, str(h.directory), json.dumps(dict(
            alias=h.cfg.alias, hostname=h.cfg.hostname, user=h.cfg.user, port=h.cfg.port)),
            json.dumps(spec)], check=True, capture_output=True, timeout=10)
        assert ssh_control.forward_statuses(h.cfg, [spec]) == ['stopped']
    finally:
        ssh_control.forward_apply(h.cfg, spec, cancel=True)


def test_foreign_listener_is_preserved(local_ssh):
    h = local_ssh
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        spec = h.rule()
        spec['bind_port'] = str(listener.getsockname()[1])
        before = ssh_control.master_pid(h.cfg)
        with pytest.raises(ssh_control.LocalPortBusy):
            ssh_control.forward_force_apply(h.cfg, spec)
        assert ssh_control.master_pid(h.cfg) == before
        with socket.create_connection(listener.getsockname(), timeout=2):
            connection, _ = listener.accept()
            connection.close()


def test_master_loss_and_replacement_do_not_reuse_stale_status(local_ssh):
    h = local_ssh
    spec = h.rule('R')
    ssh_control.forward_apply(h.cfg, spec)
    h.stop()
    try:
        assert ssh_control.forward_statuses(h.cfg, [spec]) != ['running']
        with pytest.raises(ssh_control.MasterNotRunning):
            ssh_control.forward_apply(h.cfg, spec)
    finally:
        h.start()
    assert ssh_control.forward_statuses(h.cfg, [spec]) == ['unknown']
    ssh_control.forward_apply(h.cfg, spec)
    ssh_control.forward_apply(h.cfg, spec, cancel=True)


@pytest.mark.parametrize('kind', ['L', 'R', 'D'])
@pytest.mark.parametrize('reachable', [True, False])
def test_diagnostics_distinguish_running_forward_from_target_availability(local_ssh, kind, reachable):
    h = local_ssh
    spec = h.rule(kind)
    destination = h.target_port if reachable else free_port()
    spec['dest_port'] = str(destination)
    ssh_control.forward_apply(h.cfg, spec)
    before = ssh_control.master_pid(h.cfg)
    try:
        result = forward_diagnostics.check_forward(
            h.cfg, spec, f'127.0.0.1:{destination}' if kind == 'D' else None)
        assert result.forward_state == 'running'
        assert result.listener.status == 'ok', result
        assert result.target.status == ('ok' if reachable else 'failed'), result
        assert ssh_control.forward_statuses(h.cfg, [spec]) == ['running']
        assert ssh_control.master_pid(h.cfg) == before
    finally:
        ssh_control.forward_apply(h.cfg, spec, cancel=True)


def test_diagnostics_do_not_start_stopped_forward_or_reconnect(local_ssh):
    h = local_ssh
    spec = h.rule()
    result = forward_diagnostics.check_forward(h.cfg, spec)
    assert result.forward_state == 'stopped'
    assert result.listener.status == 'skipped'
    assert result.target.status == 'ok'
    assert not ssh_control.local_port_busy('127.0.0.1', spec['bind_port'])
    h.stop()
    try:
        result = forward_diagnostics.check_forward(h.cfg, spec)
        assert result.target.status == 'unknown'
        assert not ssh_control.master_pid(h.cfg)
    finally:
        h.start()


@pytest.fixture(scope='module')
def qt_app():
    # Standalone SSH runs create Qt lazily. Keep one application alive while
    # asynchronous sessions and their deferred widget deletions are pending.
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_closing_forward_editor_keeps_real_listener_running(local_ssh, monkeypatch, qt_app, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QWidget
    import app_config
    from remote_explorer_widget import _FORWARD_DIALOGS, RemoteExplorerPanel

    host = local_ssh.cfg
    rule = local_ssh.rule()
    monkeypatch.setattr(app_config, 'get_config_path', lambda: tmp_path / 'settings.json')
    # The fixture launches its own current master outside the app's QoS bookkeeping.
    monkeypatch.setattr(ssh_control, 'master_is_pre_qos', lambda _host: False)
    window = QWidget()
    panel = RemoteExplorerPanel(theme={}, parent=window)
    window.resize(850, 620)
    window.show()
    assert panel._save_forwards(host.alias, [rule])
    try:
        panel._show_forwards_dialog(host)
        editor = _FORWARD_DIALOGS[host.alias]
        assert editor.window() is window and not editor.isWindow()

        QTest.mouseClick(editor._start_btn, Qt.MouseButton.LeftButton)
        assert ssh_control.forward_statuses(host, [rule]) == ['running']
        QTest.mouseClick(editor._close_btn, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        assert host.alias not in _FORWARD_DIALOGS
        assert window.isVisible()
        assert panel._load_forwards(host.alias) == [rule]
        with socket.create_connection(('127.0.0.1', int(rule['bind_port'])), timeout=3) as stream:
            stream.sendall(b'ping')
            assert receive(stream, 4) == b'ping'
    finally:
        ssh_control.forward_apply(host, rule, cancel=True)
        panel._forget_forwards(host.alias)
        window.close()
        window.deleteLater()


def test_sftp_recovery_preserves_live_ssh_terminal(local_ssh, monkeypatch, qt_app):
    from dataclasses import replace
    from PyQt6.QtCore import QEvent
    from PyQt6.QtTest import QTest
    import ssh_session
    from remote_explorer_widget import RemoteExplorerPanel
    from terminal_widget import TerminalWidget

    h = local_ssh
    host = replace(h.cfg, identity_file=str(h.directory / 'client_key'))
    monkeypatch.setattr(ssh_session, '_append_known_hosts', lambda entries: None)
    panel = RemoteExplorerPanel(theme={})
    term = TerminalWidget()
    opened = []
    panel.host_connected.connect(opened.append)

    def wait(check):
        until = time.monotonic() + 8
        while not check() and time.monotonic() < until:
            QTest.qWait(20)
        assert check()

    def probe(name):
        out = h.directory / name
        term._write_to_backend(f'echo $$ > {shlex.quote(str(out))}\n'.encode())
        wait(lambda: out.exists() and out.stat().st_size > 0)
        return int(out.read_text())

    try:
        term.start_process([h.ssh, '-F', os.devnull, '-S', ssh_control.control_path_for(host),
                            '-o', 'BatchMode=yes', ssh_control.ssh_target(host), '/bin/sh -s'],
                           cwd=str(h.directory))
        wait(term.is_running)
        pid = probe('pid-before')
        panel._connect_to(host)
        wait(lambda: bool(opened))
        session = panel._session
        panel._current_path = str(h.directory)
        session._client.get_transport().close()
        for _ in range(10):
            panel._connect_to(host)
        wait(lambda: session.is_alive() and panel._recovering_session is None)
        assert panel._current_path == str(h.directory)
        assert opened == [host]
        assert probe('pid-after') == pid
    finally:
        panel.close()
        term.cleanup()
        term.deleteLater()
        panel.deleteLater()
        qt_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture
def file_sessions(local_ssh, qt_app):
    """Independent SFTP and shell sessions targeting the same private test files."""
    import paramiko
    from ssh_session import SSHSession

    host = local_ssh.cfg
    client = paramiko.SSHClient()
    client.get_host_keys().add(
        f'[{host.hostname}]:{host.port}', 'ssh-ed25519',
        paramiko.Ed25519Key.from_private_key_file(str(local_ssh.directory / 'host_key')))
    client.connect(host.hostname, host.port, host.user, look_for_keys=False,
                   allow_agent=False, key_filename=str(local_ssh.directory / 'client_key'))
    sftp = SSHSession(host)
    sftp._client = client
    shell = ssh_control.ControlMasterSession(host)
    try:
        sftp._sftp = client.open_sftp()
        yield sftp, shell
    finally:
        sftp.disconnect()
        shell.disconnect()
        qt_app.processEvents()


def test_remote_inspection_reuses_the_file_connection(local_ssh, file_sessions):
    sftp, _ = file_sessions
    port = local_ssh.target_port
    assert ('127.0.0.1', port) in forward_diagnostics.discover_listeners(sftp.inspect)
    reachable = forward_diagnostics._remote_tcp(local_ssh.cfg, '127.0.0.1', port, 2,
                                                inspect=sftp.inspect)
    unreachable = forward_diagnostics._remote_tcp(local_ssh.cfg, '127.0.0.1', free_port(), 2,
                                                  inspect=sftp.inspect)
    assert reachable.status == 'ok'
    assert unreachable.status == 'failed'
    assert sftp._sftp is not None and sftp._sftp.stat('.').st_mode


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('is_directory', [False, True], ids=['file', 'directory'])
@pytest.mark.parametrize('name', ['文' * 83 + 'ab.txt', 'a' * 251 + '.txt'], ids=['utf8', 'ascii'])
def test_remote_paste_keep_both_at_filename_byte_limit(file_sessions, tmp_path, backend, is_directory, name, qt_app):
    from remote_explorer_widget import RemoteExplorerPanel

    source_parent = tmp_path / 'source'
    destination = tmp_path / 'target'
    source_parent.mkdir()
    destination.mkdir()
    assert len(name.encode('utf-8')) == 255
    source = source_parent / name
    original = destination / name
    if is_directory:
        source.mkdir()
        original.mkdir()
        (source / 'new.txt').write_text('new')
        (original / 'old.txt').write_text('original')
    else:
        source.write_text('new')
        original.write_text('original')

    panel = RemoteExplorerPanel(theme={})
    panel._session = file_sessions[backend]
    panel._current_path = str(destination)
    panel._resolve_paste_conflict = lambda *_args: ('keep', False)
    try:
        panel._clipboard_paste_into(str(destination), items=[('local', str(source))])
        copies = [path for path in destination.iterdir() if path != original]
        assert len(copies) == 1
        assert copies[0].name.endswith(' (1).txt')
        if is_directory:
            assert (original / 'old.txt').read_text() == 'original'
            assert (copies[0] / 'new.txt').read_text() == 'new'
        else:
            assert original.read_text() == 'original'
            assert copies[0].read_text() == 'new'
    finally:
        panel.close()
        panel.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('replace_at', ['confirmation-link', 'publication-link', 'publication-file'])
def test_remote_paste_preserves_changed_overwrite_destination(
        file_sessions, tmp_path, backend, replace_at, qt_app, monkeypatch):
    from remote_explorer_widget import RemoteExplorerPanel

    source_parent = tmp_path / 'source'
    destination = tmp_path / 'target'
    source_parent.mkdir()
    destination.mkdir()
    source = source_parent / 'notes.txt'
    source.write_text('incoming payload')
    target = destination / source.name
    target.write_text('old target')
    unrelated = tmp_path / 'unrelated.txt'
    unrelated.write_text('keep this content')

    panel = RemoteExplorerPanel(theme={})
    panel._session = file_sessions[backend]
    panel._current_path = str(destination)

    def replace_target():
        target.unlink()
        if replace_at.endswith('link'):
            target.symlink_to(unrelated)
        else:
            target.write_text('another writer updated the file')

    def approve(*_args):
        if replace_at.startswith('confirmation'):
            replace_target()
        return 'overwrite', False

    if replace_at.startswith('publication'):
        session = file_sessions[backend]
        original_rename = session.rename

        def rename(old, new):
            if old == str(target):
                replace_target()
            return original_rename(old, new)

        monkeypatch.setattr(session, 'rename', rename)
    panel._resolve_paste_conflict = approve
    try:
        panel._clipboard_paste_into(str(destination), items=[('local', str(source))])
        assert unrelated.read_text() == 'keep this content'
        if replace_at.endswith('link'):
            assert target.is_symlink() and target.readlink() == unrelated
        else:
            assert target.read_text() == 'another writer updated the file'
        assert list(destination.iterdir()) == [target]
    finally:
        panel.close()
        panel.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('action', ['cancel', 'close'])
def test_remote_paste_cancel_or_close_while_listing(
        file_sessions, tmp_path, backend, action, qt_app, monkeypatch):
    from PyQt6 import sip
    from PyQt6.QtCore import QEvent, QTimer
    from remote_explorer_widget import RemoteExplorerPanel

    source = tmp_path / 'notes.txt'
    source.write_text('incoming')
    destination = tmp_path / 'target'
    destination.mkdir()
    target = destination / source.name
    target.write_text('previous')

    session = file_sessions[backend]
    panel = RemoteExplorerPanel(theme={})
    panel._session = session
    panel._current_path = str(destination)
    panel._resolve_paste_conflict = lambda *_: ('overwrite', False)
    panel.show()
    listing_started = threading.Event()
    released = threading.Event()
    timer = QTimer()
    jobs = []
    listdir = session.listdir

    def wait_for_user(path, *args):
        if path == str(destination):
            listing_started.set()
            assert released.wait(5)
        return listdir(path, *args)

    def interrupt():
        if not listing_started.is_set():
            return
        timer.stop()
        try:
            job = panel._active_transfer_job()
            jobs.append(job)
            if job is None:
                return
            if action == 'cancel':
                job.reopen()
                job._button.click()
            else:
                panel.close()
                panel.deleteLater()
                qt_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        finally:
            released.set()

    monkeypatch.setattr(session, 'listdir', wait_for_user)
    timer.timeout.connect(interrupt)
    try:
        timer.start(5)
        panel._clipboard_paste_into(str(destination), items=[('local', str(source))])
        assert len(jobs) == 1 and jobs[0] is not None
        if action == 'cancel':
            assert jobs[0].was_canceled()
        else:
            assert sip.isdeleted(panel)
            assert jobs[0].task_cancellation(0).cancelled()
        assert target.read_text() == 'previous'
        assert list(destination.iterdir()) == [target]
    finally:
        timer.stop()
        released.set()
        if not sip.isdeleted(panel):
            panel.close()
            panel.deleteLater()
        qt_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('original_link', [False, True], ids=['regular-file', 'relative-link'])
def test_remote_paste_plain_overwrite_preserves_permissions_or_link_target(
        file_sessions, tmp_path, backend, original_link, qt_app):
    from remote_explorer_widget import RemoteExplorerPanel

    source_parent, destination = tmp_path / 'source', tmp_path / 'target'
    source_parent.mkdir()
    destination.mkdir()
    source = source_parent / 'report.txt'
    target = destination / source.name
    source.write_text('incoming')
    referent = tmp_path / 'referent.txt'
    if original_link:
        referent.write_text('keep the referent')
        target.symlink_to('../referent.txt')
    else:
        target.write_text('old')
        target.chmod(0o640)
    panel = RemoteExplorerPanel(theme={})
    panel._session = file_sessions[backend]
    panel._current_path = str(destination)
    panel._resolve_paste_conflict = lambda *_args: ('overwrite', False)
    try:
        panel._clipboard_paste_into(str(destination), items=[('local', str(source))])
        assert target.read_text() == 'incoming'
        if original_link:
            assert not target.is_symlink()
            assert referent.read_text() == 'keep the referent'
        else:
            assert target.stat().st_mode & 0o777 == 0o640
        assert list(destination.iterdir()) == [target]
    finally:
        panel.close()
        panel.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('direction', ['upload', 'download'])
def test_browse_uncached_directory_during_live_transfer(file_sessions, tmp_path, backend, direction):
    from threading import Event

    session = file_sessions[backend]
    source = tmp_path / 'source.bin'
    source.write_bytes(b'\x00' * (1024 * 1024))
    folder = tmp_path / 'another directory'
    folder.mkdir()
    (folder / 'read me.txt').write_text('listing from a separate channel')
    entered, release = Event(), Event()

    def progress(_done, _total):
        entered.set()
        assert release.wait(10)

    operation = (session.upload_with_progress if direction == 'upload'
                 else session.download_with_progress)
    transfer = session.submit(operation, str(source), str(tmp_path / 'destination.bin'), progress)
    try:
        assert entered.wait(5)
        listing = session.submit_listing(str(folder), False).result(timeout=5)
        assert [entry.name for entry in listing] == ['read me.txt']
        assert not transfer.done()
    finally:
        release.set()
        transfer.result(timeout=5)


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('local_ssh', [1], indirect=True)
def test_browse_falls_back_when_server_allows_only_one_channel(file_sessions, tmp_path, backend):
    from concurrent.futures import TimeoutError

    session = file_sessions[backend]
    source = tmp_path / 'source.bin'
    source.write_bytes(b'x' * (1024 * 1024))
    folder = tmp_path / 'browse'
    folder.mkdir()
    (folder / 'read me.txt').touch()
    entered, release = threading.Event(), threading.Event()

    def progress(_done, _total):
        entered.set()
        assert release.wait(5)

    transfer = session.submit(session.download_with_progress, str(source),
                              str(tmp_path / 'destination.bin'), progress)
    try:
        assert entered.wait(5)
        listing = session.submit_listing(str(folder), False)
        with pytest.raises(TimeoutError):
            listing.result(timeout=0.3)
    finally:
        release.set()
        transfer.result(timeout=5)
    assert [entry.name for entry in listing.result(timeout=5)] == ['read me.txt']


@pytest.mark.parametrize('local_ssh', [1], indirect=True)
def test_controlmaster_download_verification_waits_for_the_only_channel(
        file_sessions, tmp_path, monkeypatch):
    session = file_sessions[1]
    source, target = tmp_path / 'source.bin', tmp_path / 'target.bin'
    marker = tmp_path / 'listing-channel-open'
    folder = tmp_path / 'directory'
    folder.mkdir()
    (folder / 'file.txt').touch()
    source.write_bytes(b'transfer contents')
    original_stat, original_listdir = session.stat, session.listdir
    listings = []
    stat_count = 0

    def listdir(path, use_cache=True):
        session._run(f'touch {shlex.quote(str(marker))} && sleep 2')
        return original_listdir(path, use_cache)

    def stat(path, **options):
        nonlocal stat_count
        stat_count += 1
        if stat_count == 2:
            listings.append(session.submit_listing(str(folder), False))
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert marker.exists()
        return original_stat(path, **options)

    monkeypatch.setattr(session, 'stat', stat)
    monkeypatch.setattr(session, 'listdir', listdir)
    session.submit(session.download, str(source), str(target)).result(timeout=12)
    assert target.read_bytes() == b'transfer contents'
    assert [entry.name for entry in listings[0].result(timeout=5)] == ['file.txt']
    assert session._serial_listing.is_set()


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('direction', ['upload', 'download'])
@pytest.mark.parametrize('cancel_at_end', [False, True], ids=['first-chunk', 'last-chunk'])
def test_cancel_one_file_preserves_target_and_next_transfer(
        file_sessions, tmp_path, backend, direction, cancel_at_end):
    from ssh_process_io import TransferCancellation, TransferCancelledError

    session = file_sessions[backend]
    source = tmp_path / 'contents.bin'
    source.write_bytes(b'x' * (2 * 1024 * 1024))
    target = tmp_path / 'existing.bin'
    target.write_bytes(b'previous')
    next_target = tmp_path / 'next.bin'
    request = TransferCancellation()

    def cancel_at_boundary(done, total):
        if not cancel_at_end or done == total:
            request.cancel()

    transfer = (session.upload_with_progress if direction == 'upload'
                else session.download_with_progress)
    cancelled = session.submit(request.wrap(transfer), str(source), str(target), cancel_at_boundary)
    later = session.submit(transfer, str(source), str(next_target))
    with pytest.raises(TransferCancelledError):
        cancelled.result(timeout=5)
    later.result(timeout=5)
    assert target.read_bytes() == b'previous'
    assert next_target.read_bytes() == source.read_bytes()


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('outcome', ['cancel', 'rollback', 'collision', 'success'])
def test_structural_overwrite_paste_recovers_on_failure(
        file_sessions, tmp_path, backend, outcome, monkeypatch, qt_app):
    import explorer_clipboard
    from remote_explorer_widget import RemoteExplorerPanel
    from ssh_process_io import TransferCancelledError

    session = file_sessions[backend]
    source_dir = tmp_path / 'source'
    source_dir.mkdir()
    source = source_dir / 'atlas'
    source.write_bytes(b'new file')
    target_dir = tmp_path / 'destination'
    target_dir.mkdir()
    target = target_dir / source.name
    target.mkdir()
    original = target / 'original.txt'
    original.write_bytes(b'keep directory contents')

    def cancelled(*_args):
        raise TransferCancelledError()

    if outcome == 'cancel':
        monkeypatch.setattr(session, 'upload_with_progress', cancelled)
    elif outcome in ('rollback', 'collision'):
        real_rename = session.rename

        def fail_publication(old, new):
            if Path(old).parent.name == 'incoming' and new == str(target):
                if outcome == 'collision':
                    target.write_bytes(b'other writer')
                raise FileExistsError('injected publication conflict')
            return real_rename(old, new)

        monkeypatch.setattr(session, 'rename', fail_publication)
    monkeypatch.setattr(explorer_clipboard, 'effective_items', lambda: [('local', str(source))])
    panel = RemoteExplorerPanel(theme={})
    panel._session = session
    panel._current_path = str(target_dir)
    panel._resolve_paste_conflict = lambda *_args: ('overwrite', False)
    try:
        panel._clipboard_paste_into(str(target_dir))
        if outcome == 'success':
            assert target.read_bytes() == b'new file'
        elif outcome == 'collision':
            assert target.read_bytes() == b'other writer'
            backups = list(target_dir.glob('.stellar-replace-*/previous-*/original.txt'))
            assert len(backups) == 1
            assert backups[0].read_bytes() == b'keep directory contents'
            assert backups[0].parent.parent.stat().st_mode & 0o777 == 0o700
        else:
            assert original.read_bytes() == b'keep directory contents'
        if outcome != 'collision':
            assert list(target_dir.iterdir()) == [target]
    finally:
        panel.close()
        panel.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('keep_both', [False, True])
def test_remote_paste_preserves_a_file_created_after_the_conflict_check(
        file_sessions, tmp_path, backend, keep_both, monkeypatch, qt_app):
    import explorer_clipboard
    from remote_explorer_widget import RemoteExplorerPanel

    session = file_sessions[backend]
    source = tmp_path / 'source'
    source.mkdir()
    target = tmp_path / 'destination'
    target.mkdir()
    original = target / 'notes.txt'
    if keep_both:
        original.write_text('original')
    raced = target / ('notes (1).txt' if keep_both else 'notes.txt')
    for name in ('notes.txt', 'report.txt'):
        (source / name).write_text('clipboard content')
    real_listdir = session.listdir
    inserted = False

    def listdir(path, use_cache=True):
        nonlocal inserted
        entries = real_listdir(path, use_cache)
        if path == str(target) and not inserted:
            inserted = True
            raced.write_text('other writer')
        return entries

    monkeypatch.setattr(session, 'listdir', listdir)
    monkeypatch.setattr(explorer_clipboard, 'effective_items', lambda: [
        ('local', str(source / 'notes.txt')), ('local', str(source / 'report.txt'))])
    panel = RemoteExplorerPanel(theme={})
    panel._session = session
    panel._current_path = str(target)
    panel._resolve_paste_conflict = lambda *_args: ('keep', False)
    try:
        panel._clipboard_paste_into(str(target))
        assert raced.read_text() == 'other writer'
        assert (target / 'report.txt').read_text() == 'clipboard content'
        if keep_both:
            assert original.read_text() == 'original'
            assert (target / 'notes (2).txt').read_text() == 'clipboard content'
            assert len(list(target.iterdir())) == 4
        else:
            assert sorted(path.name for path in target.iterdir()) == ['notes.txt', 'report.txt']
    finally:
        panel.close()
        panel.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_archive_skips_selected_item_and_reports_failed_paths(file_sessions, tmp_path, backend):
    session = file_sessions[backend]
    source = tmp_path / 'source'
    source.mkdir()
    target = tmp_path / 'target'
    good = source / 'keep.txt'
    cancelled = source / 'skip.txt'
    missing = source / 'missing.txt'
    good.write_text('keep')
    cancelled.write_text('skip')
    errors = []
    skipped = session.submit(session.upload_files_tar, list(map(str, [cancelled, missing, good])),
                             str(target), should_include=lambda index: index != 0,
                             on_item_error=lambda index, _exc: errors.append(index)).result(timeout=5)
    assert errors == [1]
    assert [path for path, _error in skipped] == [str(missing)]
    assert [path.name for path in target.iterdir()] == ['keep.txt']
    assert (target / 'keep.txt').read_text() == 'keep'


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_binary_download_publishes_only_after_complete(file_sessions, tmp_path, backend):
    from zipfile import ZipFile
    source = tmp_path / 'sample atlas.zip'
    target = tmp_path / 'download.zip'
    with ZipFile(source, 'w') as archive:
        archive.writestr('tiles.bin', bytes(range(256)) * 16384)
    observed = []
    def progress(done, total):
        assert not target.exists()
        observed.append((done, total))
    session = file_sessions[backend]
    session.download_with_progress(str(source), str(target), progress)
    assert observed[-1] == (source.stat().st_size, source.stat().st_size)
    assert target.read_bytes() == source.read_bytes()
    with ZipFile(target) as archive:
        assert archive.testzip() is None
    source.write_bytes(b'')
    session.download(str(source), str(target))
    assert target.read_bytes() == b''


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('change', ['none', 'source', 'destination', 'new-destination'])
def test_download_menu_waits_for_verified_publication(
        file_sessions, tmp_path, backend, change, qt_app, monkeypatch):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QFileDialog, QMenu
    from i18n import t
    from remote_explorer_widget import RemoteExplorerPanel

    source = tmp_path / 'chart.bin'
    source.write_bytes(bytes(range(256)) * 4096)
    target = tmp_path / 'local chart.bin'
    if change != 'new-destination':
        target.write_bytes(b'previous')
    session = file_sessions[backend]
    entry = session.stat(str(source))
    panel = RemoteExplorerPanel()
    panel._session = session
    panel._stack.setCurrentWidget(panel._tree_page)
    item = panel._make_item(entry)
    panel._tree.addTopLevelItem(item)
    panel.show()
    status = panel._download_status
    release = threading.Event()
    real_download = session.download_with_progress

    def observed_download(remote, local, progress):
        def observe(done, total):
            progress(done, total)
            if done == total:
                assert release.wait(10)
        return real_download(remote, local, observe)

    def choose_download(menu, *_):
        next(action for action in menu.actions() if action.text() == t('remote.download')).trigger()

    def wait_until(check):
        deadline = time.monotonic() + 8
        while not check() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert check()

    errors = []
    monkeypatch.setattr(panel, '_toast_error', errors.append)
    monkeypatch.setattr(session, 'download_with_progress', observed_download)
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *_: (str(target), ''))
    monkeypatch.setattr(QMenu, 'exec', choose_download)
    try:
        qt_app.processEvents()
        panel._on_context_menu(panel._tree.visualItemRect(item).center())
        assert status.isVisible()
        assert status.label.text() == t('remote.download_waiting', name=source.name)
        wait_until(lambda: status.label.text() == t('remote.download_verifying', name=source.name))
        if change == 'new-destination':
            assert not target.exists()
        else:
            assert target.read_bytes() == b'previous'
        assert status.bar.isVisible()
        assert not status.folder.isVisible()
        if change == 'source':
            # Replace the directory entry while the old file is still open on the server.
            replacement = tmp_path / 'next revision.bin'
            replacement.write_bytes(b'new revision')
            replacement.replace(source)
        elif change in ('destination', 'new-destination'):
            target.write_bytes(b'local edit')
        release.set()
        wait_until(lambda: status.dismiss.isVisible())
        assert not status.bar.isVisible()
        if change == 'source':
            assert not status.folder.isVisible()
            assert status.label.text() == t('remote.download_result', saved=0, failed=1)
            assert len(errors) == 1 and str(source) in errors[0]
            assert target.read_bytes() == b'previous'
        else:
            if change in ('destination', 'new-destination'):
                assert target.read_bytes() == b'local edit'
                target = tmp_path / 'local chart (1).bin'
            assert status.folder.isVisible()
            assert status.label.text() == t('remote.download_saved', name=target.name)
            assert status.label.toolTip() == str(target)
            assert target.read_bytes() == source.read_bytes()
            assert not errors
        assert not list(tmp_path.glob('.stellar-download-*'))
    finally:
        release.set()
        panel._session = None
        panel.close()
        panel.deleteLater()
        qt_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_source_truncated_after_stat_preserves_download(file_sessions, tmp_path, backend, monkeypatch):
    source = tmp_path / 'tide readings.bin'
    source.write_bytes(b'123456789')
    target = tmp_path / 'saved.bin'
    target.write_bytes(b'keep previous')
    session = file_sessions[backend]
    transport = session if backend else session._sftp
    original_stat = transport.stat

    def truncate_after_stat(remote):
        metadata = original_stat(remote)
        source.write_bytes(b'123')
        return metadata

    monkeypatch.setattr(transport, 'stat', truncate_after_stat)
    with pytest.raises(RuntimeError) as error:
        session.download(str(source), str(target))
    assert '9' in str(error.value) and '3' in str(error.value)
    assert target.read_bytes() == b'keep previous'
    assert not list(tmp_path.glob('.stellar-download-*'))
    monkeypatch.setattr(transport, 'stat', original_stat)
    source.write_bytes(bytes(range(256)) * 1024)
    session.download(str(source), str(target))
    assert target.read_bytes() == source.read_bytes()



@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_same_size_remote_replacement_during_download(file_sessions, tmp_path, backend):
    from i18n import t
    session = file_sessions[backend]
    source = tmp_path / 'tiles.bin'
    size = 2 * 1024 * 1024
    source.write_bytes(b'A' * size)
    os.utime(source, (1700000000, 1700000000))
    replacement = tmp_path / 'replacement'
    replacement.write_bytes(b'B' * size)
    os.utime(replacement, (1700000020, 1700000020))
    target = tmp_path / 'saved.bin'
    target.write_bytes(b'previous')

    def replace_after_first_chunk(done, total):
        if replacement.exists():
            assert 0 < done < total
            replacement.replace(source)

    with pytest.raises(RuntimeError) as failed:
        session.download_with_progress(str(source), str(target), replace_after_first_chunk)
    assert str(failed.value) == t('remote.download_source_changed', name=str(source))
    assert target.read_bytes() == b'previous'
    assert not list(tmp_path.glob('.stellar-download-*'))
    session.download(str(source), str(target))
    assert target.read_bytes() == b'B' * size


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_aborting_live_download_preserves_previous_file(file_sessions, tmp_path, backend):
    source = tmp_path / 'observations.bin'
    source.write_bytes(bytes(range(256)) * 32768)
    target = tmp_path / 'previous.bin'
    target.write_bytes(b'previous')
    started = threading.Event()
    resume = threading.Event()

    def on_data(done, total):
        if not started.is_set():
            assert 0 < done < total
            started.set()
            assert resume.wait(5)

    session = file_sessions[backend]
    future = session.submit(session.download_with_progress, str(source), str(target), on_data)
    try:
        assert started.wait(5)
        assert target.read_bytes() == b'previous'
        assert len(list(tmp_path.glob('.stellar-download-*.tmp'))) == 1
        session.abort()
    finally:
        resume.set()
    with pytest.raises(Exception) as error:
        future.result(timeout=5)
    assert not isinstance(error.value, TimeoutError)
    assert target.read_bytes() == b'previous'
    assert not list(tmp_path.glob('.stellar-download-*'))


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_directory_download_uses_fresh_listing_and_publishes_once(file_sessions, tmp_path, backend):
    from explorer_common import download_staged_entry
    session = file_sessions[backend]
    source = tmp_path / 'source'
    nested = source / 'nested'
    nested.mkdir(parents=True)
    (nested / 'obsolete').touch()
    session.listdir(str(nested))
    (nested / 'obsolete').unlink()
    (nested / 'map.bin').write_bytes(bytes(range(256)) * 2048)
    legend = source / '  海图\nlegend.bin'
    legend.write_text('north')
    (source / '.empty').touch()
    target = tmp_path / 'published'
    target.mkdir()
    (target / 'old').write_text('original')
    observed = []
    def progress(path):
        def check(done, total):
            assert list(target.iterdir()) == [target / 'old']
            observed.append(path)
        return check
    download_staged_entry(session, session.stat(str(source)), str(target), 'overwrite', progress)
    assert {str(nested / 'map.bin'), str(legend)} <= set(observed)
    assert (target / 'nested/map.bin').read_bytes() == (nested / 'map.bin').read_bytes()
    assert (target / legend.name).read_text() == 'north'
    assert (target / '.empty').read_bytes() == b''
    assert not (target / 'old').exists()
    assert not (target / 'nested/obsolete').exists()
    assert not list(tmp_path.glob('.stellar-download-*'))


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_interrupted_folder_download_cleans_staging_and_can_retry(file_sessions, tmp_path, backend):
    from explorer_common import download_staged_entry

    session = file_sessions[backend]
    source = tmp_path / 'tiles'
    source.mkdir()
    for name in ('north.bin', 'south.bin'):
        (source / name).write_bytes(name.encode() * 4096)
    target = tmp_path / 'local tiles'
    target.mkdir()
    (target / 'original').write_bytes(b'old')
    entry = session.stat(str(source))
    seen = set()

    def interrupt_second(path):
        def progress(done, total):
            seen.add(path)
            if len(seen) == 2:
                raise InterruptedError('stopped during second file')
        return progress

    with pytest.raises(InterruptedError, match='second file'):
        download_staged_entry(session, entry, str(target), 'keep', interrupt_second)
    assert (target / 'original').read_bytes() == b'old'
    assert not list(tmp_path.glob('.stellar-download-*'))
    assert not (tmp_path / 'local tiles (1)').exists()
    saved = Path(download_staged_entry(session, entry, str(target), 'keep'))
    assert saved.name == 'local tiles (1)'
    for child in source.iterdir():
        assert (saved / child.name).read_bytes() == child.read_bytes()


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_copy_remote_folder_exports_verified_snapshot(file_sessions, tmp_path, qt_app, backend):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtTest import QTest
    from remote_explorer_widget import RemoteExplorerPanel
    import explorer_clipboard

    panel = RemoteExplorerPanel()
    panel._session = session = file_sessions[backend]
    source = tmp_path / 'atlas'
    source.mkdir()
    entry = session.stat(str(source))
    clipboard = qt_app.clipboard()
    snapshots = []
    try:
        for payload in (b'blue', b'gold'):
            (source / 'legend.bin').write_bytes(payload)
            panel._clipboard_copy_selection(entry)
            assert not clipboard.mimeData().hasUrls()
            deadline = time.monotonic() + 8
            while not clipboard.mimeData().hasUrls() and time.monotonic() < deadline:
                QTest.qWait(10)
            urls = clipboard.mimeData().urls()
            assert len(urls) == 1
            folder = Path(urls[0].toLocalFile())
            assert folder.name == source.name
            assert (folder / 'legend.bin').read_bytes() == payload
            assert explorer_clipboard.effective_items()[0][2:] == (str(source), session)
            snapshots.append(folder)
        assert (snapshots[0] / 'legend.bin').read_bytes() == b'blue'
    finally:
        clipboard.clear()
        explorer_clipboard.clear()
        panel._session = None
        panel.close()
        panel.deleteLater()
        qt_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_remote_list_preserves_mtime_for_sorting(file_sessions, tmp_path, backend):
    path = tmp_path / 'catalog notes.md'
    path.touch()
    for stamp in (1700000001, 1700000050):
        os.utime(path, (stamp, stamp))
        entries = file_sessions[backend].listdir(str(tmp_path), use_cache=False)
        assert [(entry.name, entry.mtime) for entry in entries] == [(path.name, stamp)]


@pytest.mark.parametrize('directory', [False, True])
def test_concurrent_create_preserves_existing_entries(file_sessions, tmp_path, directory):
    base = "new ' entry"
    (tmp_path / base).write_bytes(b'keep')
    occupied = tmp_path / (base + '2')
    occupied.mkdir()
    dangling = tmp_path / (base + '3')
    dangling.symlink_to('absent')
    start = threading.Barrier(2)

    def create(session):
        start.wait(timeout=5)
        return session.create_unique(str(tmp_path), base, directory)

    jobs = [s.submit(create, s) for s in file_sessions]
    created = {Path(job.result(timeout=10)) for job in jobs}
    assert created == {tmp_path / (base + '4'), tmp_path / (base + '5')}
    assert all(p.is_dir() if directory else p.is_file() for p in created)
    assert (tmp_path / base).read_bytes() == b'keep'
    assert not list(occupied.iterdir())
    assert dangling.is_symlink() and not dangling.exists()


def test_exact_name_rename_preserves_occupied_targets(file_sessions, tmp_path):
    for n, session in enumerate(file_sessions):
        root = tmp_path / str(n)
        root.mkdir()
        source = root / "source ' file"
        source.write_bytes(b'source')
        target = root / 'target'
        target.write_bytes(b'target')
        folder = root / 'dir'
        folder.mkdir()
        dangling = root / 'link'
        dangling.symlink_to('absent')
        for occupied in (target, folder, dangling):
            with pytest.raises(FileExistsError):
                session.rename(str(source), str(occupied))
            assert source.read_bytes() == b'source'
        assert target.read_bytes() == b'target'
        assert not list(folder.iterdir())
        assert dangling.is_symlink() and not dangling.exists()
        session.rename(str(source), str(root / 'renamed'))
        assert (root / 'renamed').read_bytes() == b'source'
        assert not source.exists()
        session.rename(str(folder), str(root / 'renamed folder'))
        assert (root / 'renamed folder').is_dir()


def test_competing_renames_keep_both_file_contents(file_sessions, tmp_path):
    target = tmp_path / 'target'
    start = threading.Barrier(2)

    def rename(session, source):
        start.wait(timeout=5)
        try:
            session.rename(str(source), str(target))
        except FileExistsError:
            return False
        return True

    sources = [tmp_path / 'one', tmp_path / 'two']
    for source in sources:
        source.write_text(source.name)
    jobs = [s.submit(rename, s, source) for s, source in zip(file_sessions, sources)]
    results = [job.result(timeout=10) for job in jobs]
    assert sorted(results) == [False, True]
    winner = sources[results.index(True)]
    loser = sources[results.index(False)]
    assert not winner.exists()
    assert target.read_text() == winner.name
    assert loser.read_text() == loser.name


def test_two_explorer_panels_edit_their_own_new_files(file_sessions, tmp_path, monkeypatch, qt_app):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtTest import QTest
    from remote_explorer_widget import RemoteExplorerPanel, _ROLE_ENTRY

    (tmp_path / 'untitled').write_bytes(b'original')
    panels = [RemoteExplorerPanel(), RemoteExplorerPanel()]
    edits = []
    try:
        for panel, session in zip(panels, file_sessions):
            panel._session = session
            panel._current_path = str(tmp_path)
            monkeypatch.setattr(panel._tree, 'editItem',
                                lambda item, column, p=panel: edits.append((p, item.data(0, _ROLE_ENTRY).path)))
            panel._new_file_at(str(tmp_path), None)
        deadline = time.monotonic() + 8
        while len(edits) < 2 and time.monotonic() < deadline:
            QTest.qWait(20)
        assert {panel for panel, _ in edits} == set(panels)
        assert {Path(path).name for _, path in edits} == {'untitled2', 'untitled3'}
        assert (tmp_path / 'untitled').read_bytes() == b'original'
    finally:
        for panel in panels:
            panel._session = None  # fixture owns the session
            panel.close()
            panel.deleteLater()
        qt_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
@pytest.mark.parametrize('search', ['', 'file', 'folder', 'blank'], ids=['tree', 'search-file', 'search-folder', 'search-blank'])
def test_folder_shortcut_creates_and_renames_on_server(
    file_sessions, tmp_path, qt_app, backend, search, activate_test_window,
):
    from PyQt6.QtCore import QEvent, QPoint, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QLineEdit
    from i18n import t
    from remote_explorer_widget import RemoteExplorerPanel

    def wait_for(check):
        deadline = time.monotonic() + 8
        while not check() and time.monotonic() < deadline:
            QTest.qWait(20)
        assert check()

    folder = tmp_path / 'photos'
    folder.mkdir()
    target = tmp_path if search == 'blank' else folder
    occupied = target / t('explorer.default_folder_name')
    occupied.write_bytes(b'keep')
    panel = RemoteExplorerPanel()
    tree = panel._tree
    try:
        panel._session = file_sessions[backend]
        panel._current_path = str(tmp_path)
        panel._stack.setCurrentWidget(panel._tree_page)
        panel.show()
        activate_test_window(panel)
        panel._populate_tree_root()
        wait_for(lambda: panel._find_item_by_path(str(folder)) is not None)
        view = tree
        item = panel._find_item_by_path(str(folder))
        if search:
            (folder / 'catalog.txt').touch()
            panel._search_edit.setText('photos' if search == 'folder' else 'catalog.txt')
            view = panel._search_results
            wait_for(lambda: view.count() and view.item(0).data(Qt.ItemDataRole.UserRole))
            item = view.item(0)
        pos = view.visualItemRect(item).center()
        if search == 'blank':
            view.setCurrentItem(item)
            pos = view.viewport().rect().bottomRight() - QPoint(2, 2)
            assert view.itemAt(pos) is None
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        QTest.keyClick(view, Qt.Key.Key_N,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        wait_for(lambda: isinstance(qt_app.focusWidget(), QLineEdit) and tree.isAncestorOf(qt_app.focusWidget()))
        editor = qt_app.focusWidget()
        created = target / editor.text()
        assert created.is_dir()
        editor.selectAll()
        QTest.keyClicks(editor, 'album')
        QTest.keyClick(editor, Qt.Key.Key_Return)
        wait_for(lambda: (target / 'album').is_dir())
        assert not created.exists()
        assert occupied.read_bytes() == b'keep'
        wait_for(lambda: panel._find_item_by_path(str(target / 'album')) is not None)
    finally:
        panel._session = None
        panel.close()
        panel.deleteLater()
        qt_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_missing_rename_source_is_not_a_name_conflict(file_sessions, tmp_path, backend):
    target = tmp_path / 'existing'
    target.write_text('keep')
    with pytest.raises((OSError, RuntimeError)) as failure:
        file_sessions[backend].rename(str(tmp_path / 'gone'), str(target))
    assert not isinstance(failure.value, FileExistsError)
    assert target.read_text() == 'keep'


@pytest.mark.parametrize('backend', [0, 1], ids=['sftp', 'controlmaster'])
def test_read_only_directory_keeps_original_entry(file_sessions, tmp_path, backend):
    existing = tmp_path / 'untitled'
    existing.write_bytes(b'keep')
    tmp_path.chmod(0o555)
    try:
        if os.access(tmp_path, os.W_OK):
            pytest.skip('Test process can write read-only directories')
        session = file_sessions[backend]
        for directory in (False, True):
            with pytest.raises((OSError, RuntimeError)):
                session.create_unique(str(tmp_path), 'untitled', directory)
        with pytest.raises((OSError, RuntimeError)) as failure:
            session.rename(str(existing), str(tmp_path / 'available'))
        assert not isinstance(failure.value, FileExistsError)
        assert list(tmp_path.iterdir()) == [existing]
        assert existing.read_bytes() == b'keep'
    finally:
        tmp_path.chmod(0o755)


@pytest.mark.parametrize('mode', ['shell', 'tmux', 'stop', 'shared', 'pause', 'cancel', 'logout'])
def test_terminal_reconnect_after_transport_loss(local_ssh, qt_app, monkeypatch, mode):
    """Sever a loopback relay. Only tmux should retain the original shell."""
    import select
    from dataclasses import replace
    from PyQt6.QtTest import QTest
    import ssh_recovery
    from terminal_widget import TerminalWidget

    persistent = mode == 'tmux'
    tmux = shutil.which('tmux')
    if persistent and not tmux:
        pytest.skip('Requires tmux')
    h = local_ssh
    sockets = []
    blackhole = threading.Event()
    resume = threading.Event()
    resume.set()

    class Relay(socketserver.BaseRequestHandler):
        def handle(self):
            sockets.append(self.request)
            if len(sockets) == 2:
                # The network has not recovered yet on the first retry.
                self.request.recv(512)
                if mode == 'cancel':
                    # Accept TCP but never send a server banner.
                    self.request.settimeout(10)
                    self.request.recv(512)
                return
            with socket.create_connection(('127.0.0.1', h.cfg.port)) as dest:
                try:
                    while True:
                        incoming, _, _ = select.select([self.request, dest], [], [], 45)
                        if not incoming:
                            return
                        for src in incoming:
                            chunk = src.recv(65536)
                            if not chunk:
                                return
                            if not resume.wait(12):
                                return
                            if self.request is sockets[0] and blackhole.is_set():
                                continue
                            (dest if src is self.request else self.request).sendall(chunk)
                except OSError:
                    return

    def wait(predicate, timeout=14):
        until = time.monotonic() + timeout
        while not predicate() and time.monotonic() < until:
            QTest.qWait(25)
        assert predicate(), (len(sockets), recovery.message, recovery.connected, recovery.block_input)

    def probe(filename):
        path = h.directory / f'{mode}-{filename}'
        term.send_text(f'echo $$ > {shlex.quote(str(path))}\r')
        wait(lambda: path.exists() and path.stat().st_size > 0)
        return path.read_text().strip()

    # Isolate both SSH and tmux from the user's configuration and active sessions.
    original = ssh_recovery.command
    sock = str(h.directory / 'tmux.sock')
    def isolated(*args):
        cmd = original(*args)
        cmd[1:1] = ['-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=accept-new',
                    '-o', f'UserKnownHostsFile={h.directory / "relay_hosts"}']
        if persistent:
            # A slow launch must not acknowledge input before tmux takes the tty.
            binary = shlex.quote(tmux)
            cmd[-1] = cmd[-1].replace('command -v tmux', f'test -x {binary}').replace(
                'exec tmux ', f'sleep 0.3; exec {binary} -S {shlex.quote(sock)} -f /dev/null ')
        return cmd

    monkeypatch.setattr(ssh_recovery, 'command', isolated)
    term = TerminalWidget()
    term.show()
    with EchoServer(('127.0.0.1', 0), Relay) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host = replace(h.cfg, alias='studio@localhost', port=server.server_address[1],
                       identity_file=str(h.directory / 'client_key'))
        recovery = ssh_recovery.SSHRecovery(term, host, str(h.directory), True, persistent)
        master = peer = None
        try:
            if mode in ('shared', 'logout'):
                ctl = ssh_control.control_path_for(host)
                args = ssh_control._master_args(host, ctl, 'no', batch=True, qos='ef')
                args.remove('-f')
                args[1:1] = ['-o', f'UserKnownHostsFile={h.directory / "relay_hosts"}']
                master = subprocess.Popen(args, stdin=subprocess.DEVNULL)
                wait(lambda: ssh_control.master_socket_exists(host))
            recovery.launch()
            wait(lambda: recovery.connected and term.is_running())
            if persistent:
                assert os.path.exists(sock), 'SSH readiness preceded tmux startup'
            pid = probe('before')
            if mode == 'logout':
                assert ssh_control.master_exit(host)
                wait(lambda: not term.is_running())
                QTest.qWait(2300)
                assert term._ssh_recovery is None and len(sockets) == 1
                return
            if mode == 'pause':
                resume.clear()
                term.send_text('echo $$ > paused-shell\r')
                QTest.qWait(6100)
                paused = h.directory / 'paused-shell'
                assert not paused.exists()
                resume.set()
                wait(lambda: paused.exists() and paused.stat().st_size > 0)
                assert paused.read_text().strip() == pid and len(sockets) == 1
                term.send_text('exit\r')
                wait(lambda: term._ssh_recovery is None)
                return
            if mode == 'cancel':
                sockets[0].shutdown(socket.SHUT_RDWR)
                wait(lambda: len(sockets) == 2 and recovery.watchdog.isActive())
                started = time.monotonic()
                recovery.cancel.click()
                assert time.monotonic() - started < 1
                assert not term.is_running() and term._ssh_recovery is None
                QTest.qWait(2300)
                assert len(sockets) == 2
                return
            if mode == 'shared':
                peer = TerminalWidget()
                peer.show()
                sibling = ssh_recovery.SSHRecovery(peer, host, str(h.directory), True, False)
                sibling.launch()
                wait(lambda: sibling.connected and peer.is_running())
                assert len(sockets) == 1
            # A network change can strand only the old TCP stream, without FIN/RST.
            blackhole.set()
            if mode == 'stop':
                term.send_text('exit\r')
                QTest.qWait(100)
                assert term.is_running()
                started = time.monotonic()
                term.stop_process()
                assert time.monotonic() - started < 1
                assert term._ssh_recovery is None and not term.is_running()
                QTest.qWait(2300)
                assert len(sockets) == 1
                return
            wait(recovery.timer.isActive, timeout=26)
            if peer is not None:
                wait(sibling.timer.isActive)
                sibling.cancel.click()
                assert not peer.is_running() and peer._ssh_recovery is None
            term.send_text('echo unexpected > bad-replay\r')
            wait(lambda: len(sockets) == 3 and recovery.connected and not recovery.block_input)
            resumed = probe('after')
            assert (resumed == pid) == persistent
            # A second outage in the same pane must get a fresh retry budget.
            sockets[-1].shutdown(socket.SHUT_RDWR)
            wait(recovery.timer.isActive)
            assert recovery.attempt == 1
            term.send_text('echo unexpected > bad-replay\r')
            wait(lambda: len(sockets) == 4 and recovery.connected and not recovery.block_input)
            assert (probe('again') == resumed) == persistent
            assert recovery.attempt == 0
            assert not (h.directory / 'bad-replay').exists()
            term.send_text('exit\r')
            wait(lambda: term._ssh_recovery is None)
            assert not term.is_running()
        finally:
            resume.set()
            term.cleanup()
            term.deleteLater()
            if peer is not None:
                peer.cleanup()
                peer.deleteLater()
            if master is not None:
                master.terminate()
                master.wait(timeout=3)
            server.shutdown()
            thread.join(timeout=2)
            if persistent and os.path.exists(sock):
                subprocess.run([tmux, '-S', sock, 'kill-server'], timeout=3)
