"""Isolated loopback checks. No real sessions or interfaces are shared."""
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QEvent, QUrl
from PyQt6.QtNetwork import QAbstractSocket
from PyQt6.QtTest import QTest
from PyQt6.QtWebSockets import QWebSocket
from PyQt6.QtWidgets import QApplication, QWidget

import mobile_terminal as mobile


def wait_for(condition):
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end
        QTest.qWait(10)


_app = None


@pytest.fixture
def share(monkeypatch, tmp_path):
    monkeypatch.setattr(mobile, "pairing_file", lambda: tmp_path / "phone.json")
    global _app
    _app = QApplication.instance() or QApplication([])
    owner = QWidget()
    term = QWidget(owner)
    term._backend = object()
    term._cleaned_up = False
    term.is_running = lambda: True
    term._screen_lock = threading.Lock()
    term.screen = SimpleNamespace(display=["Orchard", "春天"])
    writes = []
    term._write_to_backend = lambda data: writes.append(data) is None
    owner._owns_terminal = lambda item: item is term
    monkeypatch.setattr(mobile, "addresses", lambda: ["127.0.0.1"])
    dialog = mobile.Pairing(owner, term)
    dialog.show()
    dialog.start.click()
    assert dialog.server.isListening()
    assert not dialog.qr.pixmap().isNull()
    try:
        yield dialog, writes
    finally:
        if not mobile.sip.isdeleted(dialog):
            dialog.reject()
        owner.deleteLater()
        _app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        _app.processEvents()


def connect(dialog, token):
    client = QWebSocket()
    # Test-only client, connecting exclusively to our own loopback listener.
    client.sslErrors.connect(lambda _: client.ignoreSslErrors())
    replies = []
    client.textMessageReceived.connect(lambda text: replies.append(json.loads(text)))
    client.open(QUrl(f"wss://127.0.0.1:{dialog.server.serverPort()}/"))
    wait_for(lambda: client.state() == QAbstractSocket.SocketState.ConnectedState)
    client.sendTextMessage(json.dumps(token if isinstance(token, dict) else {"secret": token}))
    return client, replies


def test_one_time_pairing_approval_control_and_stop(share):
    dialog, writes = share
    wrong, replies = connect(dialog, "stale")
    wait_for(lambda: wrong.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert not replies and dialog.phone is None
    client, replies = connect(dialog, dialog.secret)
    wait_for(lambda: replies)
    assert len(replies[0]["code"]) == 6 and replies[0]["code"] in dialog.status.text()
    assert not dialog.server.isListening() and not dialog.secret
    assert not dialog.control.isEnabled()

    def send(message, expected):
        replies.clear()
        client.sendTextMessage(json.dumps(message))
        wait_for(lambda: {"accepted": expected} in replies)

    send({"text": "before"}, False)
    assert not any("screen" in reply for reply in replies)
    dialog.allow.click()
    wait_for(lambda: {"screen": "Orchard\n春天", "control": False} in replies)
    send({"key": "return"}, False)
    dialog.control.click()
    send({"text": "种子"}, True)
    send({"text": "line\n"}, False)
    send({"key": "return"}, True)
    dialog.control.click()
    send({"text": "after"}, False)
    assert writes == ["种子".encode(), b"\r"]
    dialog.reject()
    wait_for(lambda: client.state() == QAbstractSocket.SocketState.UnconnectedState)


def test_process_replacement_revokes_access(share):
    dialog, writes = share
    client, replies = connect(dialog, dialog.secret)
    wait_for(lambda: replies)
    dialog.approve()
    dialog.control.click()
    dialog.terminal._backend = object()
    client.sendTextMessage('{"text":"orchard"}')
    wait_for(lambda: client.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert not writes


def test_expired_invite(share):
    dialog, writes = share
    dialog.deadline = time.monotonic() - 1
    dialog.refresh()
    assert not dialog.secret and not dialog.server.isListening() and not writes


@pytest.mark.parametrize("text", ["", "\r", "\x03", "\x1b[A", "\x7f", "a" * 1025, "\udfff", 123])
def test_no_implicit_control_keys(text):
    assert mobile.input_bytes({"text": text}) is None


def test_invitation_certificate_is_for_tls_server(share):
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID

    dialog, _ = share
    leaf = dialog.server.sslConfiguration().localCertificate()
    cert = x509.load_der_x509_certificate(bytes(leaf.toDer()))
    extensions = cert.extensions
    assert not extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert extensions.get_extension_for_class(x509.KeyUsage).value.digital_signature
    usages = extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(usages) == [ExtendedKeyUsageOID.SERVER_AUTH]


def test_remember_reconnect_reopen_and_revoke(share):
    dialog, writes = share
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in m for m in replies))
    token = next(m["credential"] for m in replies if "credential" in m)
    assert token not in dialog.device_file.read_text()
    port = dialog.server.serverPort()
    dialog.control.setChecked(True)
    client.abort()
    wait_for(lambda: dialog.phone is None)
    bad, bad_replies = connect(dialog, {"resume": "invalid"})
    wait_for(lambda: bad.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert not bad_replies
    resumed, replies = connect(dialog, {"resume": token})
    wait_for(lambda: any(m.get("control") for m in replies))
    owner, term = dialog.parent(), dialog.terminal
    dialog.reject()
    wait_for(lambda: resumed.state() == QAbstractSocket.SocketState.UnconnectedState)
    again = mobile.Pairing(owner, term)
    again.show()
    again.open_saved()
    assert again.server.serverPort() == port
    client, replies = connect(again, {"resume": token})
    wait_for(lambda: any("screen" in m for m in replies))
    assert not replies[-1]["control"]
    path = again.device_file
    again.forget()
    wait_for(lambda: client.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert not path.exists() and not writes


def test_select_and_remove_other_window_without_redirecting_input(share):
    dialog, writes = share
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.approve()
    wait_for(lambda: any("panes" in m for m in replies))
    assert len(replies[-1]["panes"]) == 1
    other = QWidget()
    pane = QWidget(other)
    pane._backend = object()
    pane._cleaned_up = False
    pane.is_running = lambda: True
    pane._screen_lock = threading.Lock()
    pane.screen = SimpleNamespace(display=["Garden"])
    pane.get_split_label = lambda: "Seeds"
    typed = []
    pane._write_to_backend = lambda data: typed.append(data) is None
    other.tab_terminals = {0: [pane]}
    other.tab_widget = SimpleNamespace(tabText=lambda _: "Garden")
    other._owns_terminal = lambda item: item is pane
    try:
        dialog.multiple.click()
        wait_for(lambda: len(replies[-1].get("panes", [])) == 2)
        key = replies[-1]["panes"][1]["id"]
        client.sendTextMessage(json.dumps({"select": key}))
        wait_for(lambda: replies[-1].get("screen") == "Garden")
        dialog.control.click()
        client.sendTextMessage(json.dumps({"target": dialog.primary, "text": "oops"}))
        wait_for(lambda: replies[-1].get("accepted") is False)
        client.sendTextMessage(json.dumps({"target": key, "text": "ok"}))
        wait_for(lambda: typed == [b"ok"])
        pane._backend = object()
        client.sendTextMessage(json.dumps({"target": key, "text": "stale"}))
        wait_for(lambda: dialog.selected == dialog.primary)
        assert not writes and typed == [b"ok"] and not dialog.control.isChecked()
    finally:
        other.deleteLater()


@pytest.mark.parametrize("name,normal,app", [
    ("escape", b"\x1b", b"\x1b"), ("tab", b"\t", b"\t"), ("interrupt", b"\x03", b"\x03"),
    ("up", b"\x1b[A", b"\x1bOA"), ("down", b"\x1b[B", b"\x1bOB"),
    ("right", b"\x1b[C", b"\x1bOC"), ("left", b"\x1b[D", b"\x1bOD"),
    ("backspace", b"\x7f", b"\x7f"), ("backtab", b"\x1b[Z", b"\x1b[Z"),
    ("raw", None, None), ([], None, None),
])
def test_phone_key_sequences(name, normal, app):
    assert mobile.input_bytes({"key": name}) == normal
    assert mobile.input_bytes({"key": name}, True) == app


def test_offline_events_are_bounded_and_never_include_output(share):
    dialog, _ = share
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in m for m in replies))
    token = next(m["credential"] for m in replies if "credential" in m)
    client.abort()
    wait_for(lambda: dialog.phone is None)
    for _ in range(35):
        dialog.record_event(dialog.primary, "idle")
    dialog.record_event(dialog.primary, "waiting")
    resumed, frames = connect(dialog, {"resume": token})
    wait_for(lambda: any("events" in m for m in frames))
    history = frames[-1]["events"]
    assert len(history) == len({row["id"] for row in history}) == 32
    assert history[-1]["kind"] == "waiting"
    assert all(set(row) == {"kind", "target", "time", "id"} for row in history)
    resumed.abort()
