"""Exercise the platform OpenSSH client and real PTY/ConPTY over loopback."""
import os
import socket
import threading
import time

import paramiko
import pytest
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

import ssh_recovery
from ssh_session import HostConfig
from terminal_widget import TerminalWidget


@pytest.mark.skipif(os.environ.get("STELLAR_SSH_INTEGRATION") != "1", reason="Opt-in loopback SSH")
def test_client_recovers_on_native_terminal(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    key = paramiko.RSAKey.generate(2048)
    commands = []
    channels = []
    transports = []
    done = threading.Event()

    class Server(paramiko.ServerInterface):
        def check_auth_none(self, username):
            return paramiko.AUTH_SUCCESSFUL if username == 'demo' else paramiko.AUTH_FAILED

        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED

        def check_channel_pty_request(self, *args):
            return True

        def check_channel_exec_request(self, channel, command):
            commands.append(command)
            channels.append(channel)
            return True

    def serve():
        while not done.is_set():
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            transport = paramiko.Transport(client)
            transports.append(transport)
            transport.add_server_key(key)
            transport.start_server(server=Server())
            channel = transport.accept(5)
            if channel:
                while transport.is_active() and not done.wait(0.02):
                    if channel in channels:
                        channel.sendall(ssh_recovery._READY + b'\r\n')
                        break

    config = tmp_path / 'client'
    config.write_text('IdentityAgent none\nIdentitiesOnly yes\nIdentityFile none\n'
                      'StrictHostKeyChecking accept-new\nUserKnownHostsFile "'
                      + (tmp_path / 'hosts').as_posix() + '"\n')
    original = ssh_recovery.command

    def isolated(*args):
        argv = original(*args)
        argv[1:1] = ['-F', str(config)]
        return argv

    monkeypatch.setattr(ssh_recovery, 'command', isolated)
    monkeypatch.setattr('ssh_control.master_socket_exists', lambda h: False)
    term = TerminalWidget()
    term.show()

    exits = []

    def wait(condition):
        deadline = time.monotonic() + 12
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(25)
        assert condition(), (len(commands), recovery.message, recovery.tail[-500:], exits)

    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(0.2)
        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        host = HostConfig('demo@localhost', '127.0.0.1', user='demo', port=listener.getsockname()[1])
        recovery = ssh_recovery.SSHRecovery(term, host, None, True, True)
        finished = recovery.finished

        def record_exit(status):
            exits.append((status, recovery.tail[-180:]))
            return finished(status)

        monkeypatch.setattr(recovery, 'finished', record_exit)
        try:
            recovery.launch()
            wait(lambda: recovery.connected)
            assert b'new-session' in commands[0]
            transports[0].close()
            wait(recovery.timer.isActive)
            term.send_text('discard-me\r')
            wait(lambda: len(commands) == 2 and recovery.connected and not recovery.block_input)
            assert b'attach-session' in commands[1]
            assert all(recovery.session.encode() in cmd for cmd in commands)
            term.send_text('resumed\r')
            received = bytearray()

            def resumed():
                if channels[1].recv_ready():
                    received.extend(channels[1].recv(4096))
                return b'resumed' in received

            wait(resumed)
            assert b'discard-me' not in received
            channels[1].send_exit_status(0)
            channels[1].close()
            wait(lambda: term._ssh_recovery is None)
        finally:
            done.set()
            term.cleanup()
            term.deleteLater()
            app.processEvents()
            for transport in transports:
                transport.close()
            worker.join(6)
