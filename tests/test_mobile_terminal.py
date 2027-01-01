"""Isolated loopback checks. No real sessions or interfaces are shared."""
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QEvent, Qt, QUrl
from PyQt6.QtNetwork import QAbstractSocket
from PyQt6.QtTest import QTest
from PyQt6.QtWebSockets import QWebSocket
from PyQt6.QtWidgets import QApplication, QMainWindow, QPushButton, QWidget

import mobile_terminal as mobile


def wait_for(condition):
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end
        QTest.qWait(10)


_app = None


@pytest.fixture
def share(monkeypatch, tmp_path):
    from scripts.phone_test_vault import TestVault
    vault = TestVault()
    monkeypatch.setattr(mobile.mobile_keys, "_backend", lambda: vault)
    monkeypatch.setattr(mobile, "pairing_file", lambda: tmp_path / "phone.json")
    monkeypatch.setattr(mobile, "safety_store", lambda: mobile.QSettings(
        str(tmp_path / "review.ini"), mobile.QSettings.Format.IniFormat))
    monkeypatch.setattr(mobile, "_pending_reviews", set())
    monkeypatch.setattr(mobile, "_share_history", mobile.deque(maxlen=100))
    monkeypatch.setattr(mobile, "_connection_events", mobile.deque(maxlen=100))
    global _app
    _app = QApplication.instance() or QApplication([])
    owner = QMainWindow()
    term = QWidget(owner)
    term._backend = object()
    term._cleaned_up = False
    term.is_running = lambda: True
    term.get_cwd = lambda: None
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
    host = dialog.server.serverAddress()
    assert host.isLoopback()
    client.open(QUrl("wss://" + mobile.endpoint_label(host.toString(), dialog.server.serverPort()) + "/"))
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


def test_hide_preserves_input_and_restores_from_badge_or_menu(share):
    dialog, writes = share
    assert dialog.hide_button.isHidden()
    client, replies = connect(dialog, dialog.secret)
    wait_for(lambda: replies)
    dialog.allow.click()
    dialog.control.click()
    dialog.hide_button.click()
    assert not dialog.isVisible() and not dialog.sharing_badge.isHidden()
    client.sendTextMessage(json.dumps({"text": "seed"}))
    wait_for(lambda: writes == [b"seed"])
    badge = dialog.sharing_badge
    badge.click()
    wait_for(badge.popup.isVisible)
    action = next(a for a in badge.popup.actions() if a.objectName() == "phoneDevice")
    QTest.mouseClick(badge.popup, Qt.MouseButton.LeftButton, pos=badge.popup.actionGeometry(action).center())
    wait_for(dialog.isVisible)
    assert not badge.isHidden()
    dialog.hide_button.click()
    mobile.show_pairing(QWidget())
    assert dialog.isVisible() and dialog.control.isChecked()
    dialog.close()
    QTest.qWait(30)
    assert not dialog.isVisible() and dialog.approved and dialog.control.isChecked()
    badge.click()
    QTest.keyClick(badge.popup, Qt.Key.Key_Down)
    QTest.keyClick(badge.popup, Qt.Key.Key_Down)
    QTest.keyClick(badge.popup, Qt.Key.Key_Return)
    wait_for(dialog.isVisible)
    dialog.close_button.click()
    wait_for(lambda: client.state() == QAbstractSocket.SocketState.UnconnectedState)


def test_one_status_entry_for_all_hosted_phones(share):
    first, _ = share
    owner = first.parent()
    owner.show()
    first.nickname.setText("Birch & Oak")
    phone, replies = connect(first, {"secret": first.secret, "v": 2})
    wait_for(lambda: replies)
    first.approve()
    first.hide_sharing()
    badge = first.sharing_badge
    owner._current_active_terminal = lambda: first.terminal

    def click_menu_item(name):
        badge.click()
        wait_for(badge.popup.isVisible)
        action = next(a for a in badge.popup.actions() if a.objectName() == name)
        QTest.mouseClick(badge.popup, Qt.MouseButton.LeftButton, pos=badge.popup.actionGeometry(action).center())

    click_menu_item("phonePair")
    second = next(w for w in owner.findChildren(mobile.Pairing) if w.isVisible())
    assert second.device_file != first.device_file and second.terminal is first.terminal
    second.start.click()
    other, messages = connect(second, {"secret": second.secret, "v": 2})
    wait_for(lambda: messages)
    second.remember.setChecked(True)
    second.approve()
    second.hide_sharing()
    other.abort()
    wait_for(lambda: second.connection_state() == "waiting")
    assert badge is second.sharing_badge
    assert owner.statusBar().findChildren(mobile.PhoneShareStatus) == [badge]
    assert "· 2" in badge.text() and "Birch" not in badge.text()
    assert str(second.server.serverPort()) not in badge.text()
    badge.click()
    wait_for(badge.popup.isVisible)
    rows = [a for a in badge.popup.actions() if a.objectName() == "phoneDevice"]
    assert len(rows) == 2
    assert first.state_label() in rows[0].text() and second.state_label() in rows[1].text()
    assert str(second.server.serverPort()) in rows[1].text()
    first.latency_ms = 23
    first.update_latency_tip()
    assert "23 ms" in rows[0].text()
    QTest.mouseClick(badge.popup, Qt.MouseButton.LeftButton, pos=badge.popup.actionGeometry(rows[1]).center())
    wait_for(second.isVisible)
    assert not first.isVisible() and "· 2" in badge.text()
    second.hide_sharing()
    badge.click()
    second.reject()
    wait_for(lambda: "· 1" in badge.text() and not badge.popup.isVisible())
    assert first.approved and phone.isValid()
    click_menu_item("phoneOverview")
    overview = owner.findChild(mobile.ShareOverview)
    assert overview.isVisible() and overview.table.rowCount() == 1
    assert "Birch" in overview.table.item(0, 0).text()
    overview.close()
    first.reject()
    assert badge.isHidden()


def test_status_menu_keyboard_reopen_and_live_updates(share):
    dialog, _ = share
    dialog.parent().show()
    phone, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.approve()
    dialog.hide_sharing()
    badge = dialog.sharing_badge
    for i in range(12):
        badge.click()
        wait_for(badge.popup.isVisible)
        QTest.keyClick(badge.popup, Qt.Key.Key_Down)
        QTest.keyClick(badge.popup, Qt.Key.Key_Down)
        action = badge.rows[dialog][0]
        assert badge.popup.activeAction() == action
        dialog.latency_ms = 1000 + i
        dialog.update_latency_tip()
        assert f"{1000 + i} ms" in action.text()
        assert badge.popup.activeAction() == action
        if i % 2:
            QTest.keyClick(badge.popup, Qt.Key.Key_Return)
            wait_for(dialog.isVisible)
            dialog.hide_sharing()
        else:
            QTest.keyClick(badge.popup, Qt.Key.Key_Escape)
            assert not dialog.isVisible()
        assert not badge.rows and not badge.popup.isVisible()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert len(badge.popup.findChildren(mobile.QWidgetAction)) == 1
    assert phone.isValid()


def test_hidden_temporary_share_ends_on_disconnect(share):
    dialog, _ = share
    client, replies = connect(dialog, dialog.secret)
    wait_for(lambda: replies)
    dialog.allow.click()
    dialog.hide_button.click()
    client.abort()
    wait_for(lambda: mobile.sip.isdeleted(dialog) or not dialog.timer.isActive())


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
    wait_for(lambda: any("connectionID" in m for m in replies))
    trace = next(m["connectionID"] for m in replies if "connectionID" in m)
    assert len(trace) == 12 and trace == dialog.connection_id
    assert trace in mobile.connection_report() and token not in mobile.connection_report()
    port = dialog.server.serverPort()
    dialog.control.setChecked(True)
    dialog.share_presets.setChecked(True)
    dialog.launch.setChecked(True)
    dialog.codex_profiles.setChecked(True)
    dialog.codex_full.setChecked(True)
    client.abort()
    wait_for(lambda: dialog.phone is None)
    bad, bad_replies = connect(dialog, {"resume": "invalid"})
    wait_for(lambda: bad.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert not bad_replies
    resumed, replies = connect(dialog, {"resume": token})
    wait_for(lambda: any(m.get("control") for m in replies))
    assert replies[-1]["connectionID"] != trace
    assert trace + "  disconnected" in mobile.connection_report()
    owner, term = dialog.parent(), dialog.terminal
    dialog.reject()
    wait_for(lambda: resumed.state() == QAbstractSocket.SocketState.UnconnectedState)
    again = mobile.Pairing(owner, term)
    again.show()
    again.open_saved()
    assert again.server.serverPort() == port
    assert again.pair_another.isVisible() and again.start.isHidden()
    again.hide_button.click()
    client, replies = connect(again, {"resume": token})
    wait_for(lambda: any("screen" in m for m in replies))
    assert replies[-1]["control"]
    assert replies[-1]["presetAccess"] and again.share_presets.isChecked()
    assert again.codex_profiles.isChecked() and again.codex_full.isChecked()
    again.launch.setChecked(False)
    assert not again.codex_profiles.isChecked() and not again.codex_full.isChecked()
    assert not again.isVisible()
    mobile.show_pairing(owner)
    assert again.isVisible()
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
    other = QMainWindow()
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
        assert replies[-1]["panePeek"]
        session = replies[-1]["panes"][1]["session"]
        pane._output_revision = 2

        def peek(ticket, **changes):
            message = dict({"peek": ticket, "target": key, "session": session}, **changes)
            client.sendTextMessage(json.dumps(message))
            wait_for(lambda: any(m.get("peek") == ticket for m in replies))
            return next(m for m in replies if m.get("peek") == ticket)

        assert peek("unknown", target="missing") == {"peek": "unknown"}
        assert peek("replaced", session="old") == {"peek": "replaced"}
        assert peek("invalid", text="extra") == {"peek": "invalid"}
        assert peek("read") == {"peek": "read", "snapshot": "Garden"}
        assert dialog.selected == dialog.primary and not writes and not typed
        assert dialog.pane_info(key)["unread"] == "1"
        client.sendTextMessage(json.dumps({"select": key}))
        wait_for(lambda: replies[-1].get("screen") == "Garden")
        dialog.control.click()
        client.sendTextMessage(json.dumps({"target": dialog.primary, "text": "oops"}))
        wait_for(lambda: replies[-1].get("accepted") is False)
        client.sendTextMessage(json.dumps({"target": key, "text": "ok"}))
        wait_for(lambda: typed == [b"ok"])
        pane._backend = object()
        client.sendTextMessage(json.dumps({"target": key, "text": "stale"}))
        wait_for(lambda: dialog.selected not in dialog.targets)
        assert not writes and typed == [b"ok"]
        assert dialog.primary in dialog.targets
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


def test_multiline_only_when_bracketed(share):
    from terminal_input import TerminalInputMixin
    dialog, writes = share
    term = dialog.terminal
    term._is_bracketed_paste_enabled = lambda: False
    term._prepare_paste_text = lambda text: TerminalInputMixin._prepare_paste_text(term, text)
    term._write_paste = lambda data, **kw: TerminalInputMixin._write_paste(term, data, **kw)
    term._begin_input_line = lambda: None
    assert not mobile.phone_paste(term, "line one\nline two")
    term._is_bracketed_paste_enabled = lambda: True
    for text in ["", "\n", "a\x1b[201~\nb", "a\0", "x"*32769, "a\x03", ["bad"]]:
        assert not mobile.phone_paste(term, text)
    assert mobile.phone_paste(term, "春天\r\n果园\n")
    assert writes == ["\x1b[200~春天\r果园\x1b[201~".encode()]


def test_phone_jpeg_requires_live_permission(share, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from PyQt6.QtCore import QBuffer, QIODevice
    from PyQt6.QtGui import QImage

    dialog, _ = share
    term = dialog.terminal
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in m for m in frames))
    token = next(m["credential"] for m in frames if "credential" in m)
    term._image_save_candidates = lambda: [tmp_path]
    delivered = []
    term._type_media_path = lambda path, *_: delivered.append(path) is None
    image = QImage(650, 420, QImage.Format.Format_RGB32)
    image.fill(0xFFC360)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buf, "JPEG")
    payload = dialog.primary.encode() + bytes(buf.data())

    def send(data, ok):
        frames.clear()
        client.sendBinaryMessage(data)
        wait_for(lambda: any(m.get("accepted") is ok for m in frames))

    with ThreadPoolExecutor(max_workers=1) as pool:
        term._get_clipboard_executor = lambda: pool
        send(payload, False)
        dialog.control.click()
        send(dialog.primary.encode()+b"invalid", False)
        send(b"x"*24 + payload[24:], False)
        assert not delivered
        tagged = payload[:24] + b"STI1" + bytes(range(16)) + payload[24:]
        # Disconnect after the terminal accepts the path but before the ACK
        # reaches the client. Retry on a new authenticated socket.
        def drop_after_paste(path, *_):
            delivered.append(path)
            dialog.phone.abort()
            return True

        term._type_media_path = drop_after_paste
        client.sendBinaryMessage(tagged)
        wait_for(lambda: delivered and dialog.phone is None)
        assert not any(m.get("accepted") for m in frames)
        client, frames = connect(dialog, {"resume": token})
        wait_for(lambda: any(m.get("control") for m in frames))
        term._type_media_path = lambda path, *_: delivered.append(path) is None
        send(tagged, True)
        send(tagged + b"x", False)
        assert len(delivered) == 1
        assert QImage(delivered[0]).size() == image.size()
        for index in range(6):
            block = tagged[:28] + bytes([index]) * 16 + tagged[44:]
            frames.clear()
            client.sendBinaryMessage(block)
            wait_for(lambda: dialog.image_job is not None)
            for line in range(30):
                term.screen.display = [f"Page {index}-{line}"]
                dialog.refresh()
            # The server can paste before the client receives its ACK. Drain
            # that response before retrying, so it cannot acknowledge the retry.
            wait_for(lambda: any(m.get("accepted") is True for m in frames))
            assert len(delivered) == index + 2
            send(block, True)
            assert len(delivered) == index + 2
        send(payload, True)  # Legacy client with no ID
        assert len(delivered) == len(set(delivered)) == 8
        assert dialog.image_job is None
        gate = threading.Event()
        pool.submit(gate.wait, 3)
        client.sendBinaryMessage(payload)
        wait_for(lambda: dialog.image_job is not None)
        dialog.control.click()
        gate.set()
    assert len(delivered) == len(list(tmp_path.glob("*.png"))) == 8


def test_phone_repeated_network_changes_and_sleep(share):
    dialog, writes = share
    phone, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in m for m in replies))
    token = next(m["credential"] for m in replies if "credential" in m)
    dialog.control.click()
    for attempt in range(10):
        phone.sendTextMessage(json.dumps({"text": str(attempt), "target": dialog.primary}))
        wait_for(lambda: len(writes) == attempt + 1)
        old = phone
        if attempt % 3 == 0:
            dialog.deadline = time.monotonic() - 1
        if attempt % 3 == 1:
            phone.abort()
            wait_for(lambda: dialog.phone is None)
        phone, replies = connect(dialog, {"resume": token})
        wait_for(lambda: any(m.get("control") for m in replies))
        wait_for(lambda: old.state() == QAbstractSocket.SocketState.UnconnectedState)
        assert len(dialog.clients) == 1 and dialog.approved
        assert writes == [str(i).encode() for i in range(attempt + 1)]
    dialog.deadline = time.monotonic() - 1
    dialog.refresh()
    wait_for(lambda: dialog.phone is None)
    assert not dialog.approved and dialog.server.isListening()


def test_project_launch_is_scoped_and_revocable(share, tmp_path):
    dialog, writes = share
    dialog.terminal.get_cwd = lambda: None
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.approve()
    dialog.control.setChecked(True)
    wait_for(lambda: replies[-1].get("control"))
    assert replies[-1]["projects"] == []
    project = tmp_path / "Seedlings"
    project.mkdir()
    dialog.launch.setChecked(True)
    dialog.add_project(project)
    dialog.add_project(project)
    dialog.terminal._last_interaction_sig = "private"
    dialog.refresh_if_active()
    wait_for(lambda: replies[-1].get("projects"))
    assert len(replies[-1]["projects"]) == 1
    assert replies[-1]["panes"][0]["state"] == "waiting"
    token = replies[-1]["projects"][0]["id"]
    request = {"launch": "shell", "target": dialog.primary, "project": token}

    def denied(**changes):
        replies.clear()
        client.sendTextMessage(json.dumps({**request, **changes}))
        wait_for(lambda: any(item.get("accepted") is False for item in replies))

    denied(project=str(project))
    denied(launch="other")
    denied(target="stale")
    denied(arguments=["--other"])
    project.rmdir()
    denied()
    project.mkdir()
    dialog.control.setChecked(False)
    assert not dialog.launch.isChecked() and not dialog.projects
    dialog.control.setChecked(True)
    dialog.launch.setChecked(True)
    denied()
    assert not writes
    client.close()


def test_phone_image_rechecks_local_destination_after_encoding(share, tmp_path, monkeypatch):
    from concurrent.futures import Future

    dialog, _ = share
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    dialog.control.setChecked(True)
    owner, term = dialog.parent(), dialog.terminal
    pending = Future()
    term._get_clipboard_executor = lambda: SimpleNamespace(submit=lambda *_: pending)
    term._image_save_candidates = lambda: [tmp_path]
    delivered = []
    term._type_media_path = lambda path, *_: delivered.append(path) is None
    monkeypatch.setattr(owner, "_ssh_args_under", lambda _: None, raising=False)
    client.sendBinaryMessage(dialog.primary.encode() + b"photo")
    wait_for(lambda: dialog.image_job is not None)
    # The same shell can enter SSH without changing the terminal or its backend.
    monkeypatch.setattr(owner, "_ssh_args_under", lambda _: ["ssh", "orchard.invalid"])
    path = tmp_path / "orchard.png"
    path.touch()
    pending.set_result(str(path))
    wait_for(lambda: any("accepted" in m for m in frames))
    assert not delivered and not path.exists()
    assert any(m.get("accepted") is False for m in frames)
    client.close()


def test_remembered_phone_control_does_not_survive_offline_revocation(share):
    dialog, writes = share
    dialog.terminal.get_cwd = lambda: None
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in m for m in frames))
    token = next(m["credential"] for m in frames if "credential" in m)
    dialog.control.setChecked(True)
    dialog.launch.setChecked(True)
    client.abort()
    wait_for(lambda: dialog.phone is None)
    dialog.control.setChecked(False)
    phone, frames = connect(dialog, {"resume": token})
    wait_for(lambda: any("screen" in m for m in frames))
    assert not frames[-1]["control"] and not frames[-1]["projects"]
    phone.sendTextMessage(json.dumps({"key": "return", "target": dialog.primary}))
    wait_for(lambda: any(m.get("accepted") is False for m in frames))
    assert not writes
    phone.close()


def test_phone_cursor_follows_terminal_cells_and_empty_lines():
    from terminal_screen import CompatibleHistoryScreen
    screen = CompatibleHistoryScreen(40, 8)
    screen.draw("春🌱e\u0301  tree")
    screen.cursor.x = 7
    text, offset = mobile.phone_screen(screen, True)
    assert text.endswith("  tree")
    assert offset == len(text.split("tree")[0].encode("utf-16-le")) // 2
    screen.cursor_position(4, 3)
    blank, offset = mobile.phone_screen(screen, True)
    assert blank == text + "\n\n\n  "
    assert offset == len(blank.encode("utf-16-le")) // 2
    screen.cursor.hidden = True
    assert mobile.phone_screen(screen, True) == (text, None)
    assert mobile.phone_screen(screen, False) == (text, None)


def test_phone_cursor_moves_without_new_text(share):
    from terminal_screen import CompatibleHistoryScreen
    dialog, _ = share
    screen = dialog.terminal.screen = CompatibleHistoryScreen(40, 8)
    screen.draw("orchard")
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    wait_for(lambda: frames[-1].get("cursor") == 7)
    screen.cursor_back(2)
    dialog.refresh()
    wait_for(lambda: frames[-1].get("cursor") == 5)
    assert frames[-1]["screen"] == "orchard"
    client.close()


def test_saved_sharing_options_restore_before_connect_and_clear_on_revoke(share, tmp_path):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    term.get_cwd = lambda: str(tmp_path)
    owner._window_cwd = str(tmp_path.resolve())
    panel = SimpleNamespace(_ordered_main_windows=lambda app: [owner], _folder_aliases={}, _folder_key=lambda w: "")
    owner._iter_navigators = lambda: [panel]
    dialog.multiple.click()
    dialog.window_list.click()
    phone, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in m for m in replies))
    token = next(m["credential"] for m in replies if "credential" in m)
    dialog.control.click()
    dialog.launch.click()
    saved = dialog.settings()
    assert all(saved.values())
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)

    again = mobile.Pairing(owner, term)
    assert again.settings() == saved and not again.server.isListening()
    assert list(again.projects.values()) == [tmp_path.resolve()]
    again.open_saved()
    phone, replies = connect(again, {"resume": token})
    wait_for(lambda: any(m.get("projects") for m in replies))
    assert replies[-1]["control"] and again.multiple.isChecked()
    assert replies[-1]["windows"][0]["project"] == replies[-1]["projects"][0]["id"]
    again.control.click()
    again.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)

    last = mobile.Pairing(owner, term)
    assert last.settings() == {"multiple": True, "control": False, "launch": False}
    last.forget()
    fresh = mobile.Pairing(owner, term)
    assert not any(fresh.settings().values()) and not fresh.control.isEnabled()
    fresh.reject()


def test_new_invitation_does_not_inherit_remembered_access(share):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    path = dialog.device_file
    dialog.reject()
    mobile.save_device(path, {"hash": "a" * 64})
    saved = mobile.Pairing(owner, term)
    assert not any(saved.settings().values())
    saved.multiple.click()
    saved.control.click()
    saved.launch.click()
    saved.share_presets.click()
    saved.codex_profiles.click()
    saved.codex_full.click()
    assert saved.codex_full.isChecked()
    assert all(saved.settings().values())
    saved.start.click()
    assert not any(saved.settings().values()) and not saved.control.isEnabled()
    assert not saved.share_presets.isChecked()
    assert not saved.codex_profiles.isChecked() and not saved.codex_full.isChecked()
    assert all(json.loads(path.read_text())["settings"].values())
    assert saved.device_file != path and not saved.remember.isHidden() and saved.revoke.isHidden()
    saved.reject()


def test_old_dialog_cannot_restore_revoked_permissions(share):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    path = dialog.device_file
    dialog.reject()
    mobile.save_device(path, {"hash": "b" * 64, "settings": {"control": "false", "launch": True}})
    stale = mobile.Pairing(owner, term)
    assert not any(stale.settings().values())
    mobile.save_device(path, {"hash": "c" * 64})
    stale.control.click()
    assert json.loads(path.read_text()) == {"hash": "c" * 64}
    assert not stale.settings_warning.isHidden()
    stale.revoke.click()
    assert path.exists() and not stale.revoke.isEnabled()
    stale.reject()


def test_close_unapproved_invitation_cancels(share):
    dialog, _ = share
    dialog.close()
    assert not dialog.server.isListening() and not dialog.secret


@pytest.mark.parametrize("entry", ["button", "menu"])
def test_multiple_phones_share_reconnect_and_revoke_independently(share, entry):
    first, writes = share

    def remember(window, name):
        client, messages = connect(window, {"secret": window.secret, "v": 2})
        wait_for(lambda: messages)
        window.nickname.setText(name)
        window.remember.setChecked(True)
        window.approve()
        wait_for(lambda: any("credential" in m for m in messages))
        return client, next(m["credential"] for m in messages if "credential" in m)

    one, key1 = remember(first, "Birch")
    first.control.click()
    assert first.pair_another.isVisible()
    if entry == "button":
        QTest.mouseClick(first.pair_another, Qt.MouseButton.LeftButton)
    else:
        first.populate_devices()
        first.device_menu.actions()[-1].trigger()
    second = next(w for w in QApplication.topLevelWidgets()
                  if isinstance(w, mobile.Pairing) and w is not first and w.isVisible())
    assert second.start.isVisible() and second.pair_another.isHidden()
    assert not second.server.isListening()
    second.start.click()
    assert not second.qr.pixmap().isNull()
    two, key2 = remember(second, "Cedar")
    assert first.device_file != second.device_file and len(mobile.paired_files()) == 2
    assert first.control.isChecked() and not second.control.isChecked()
    assert "Cedar" in second.devices.text()
    two.sendTextMessage(json.dumps({"target": second.primary, "text": "two"}))
    one.sendTextMessage(json.dumps({"target": first.primary, "text": "one"}))
    wait_for(lambda: writes)
    assert writes == [b"one"]
    first.pages.setCurrentIndex(2)
    assert first.overview.count() == 2
    menu = mobile.phone_menu(first.parent())
    cedar = next(a.menu() for a in menu.actions() if "Cedar" in a.text())
    commands = next(a for a in cedar.actions() if a.isCheckable())
    commands.trigger()
    assert first.control.isChecked() and second.control.isChecked()
    commands.trigger()
    assert first.control.isChecked() and not second.control.isChecked()
    two.abort()
    wait_for(lambda: second.phone is None)
    assert any(second.state_label() in first.overview.item(i).text() for i in range(2))
    second.close()
    QTest.qWait(30)
    assert second.persistent and not second.isVisible() and second.server.isListening()
    wrong, _ = connect(second, {"resume": key1})
    wait_for(lambda: wrong.state() == QAbstractSocket.SocketState.UnconnectedState)
    two, messages = connect(second, {"resume": key2})
    wait_for(lambda: any("screen" in m for m in messages))
    first.open_phone(second.device_file)
    assert second.isVisible()
    first.forget()
    wait_for(lambda: one.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert mobile.paired_files() == [second.device_file]
    assert second.approved and two.state() == QAbstractSocket.SocketState.ConnectedState
    owner, term = second.parent(), second.terminal
    second.reject()
    wait_for(lambda: two.state() == QAbstractSocket.SocketState.UnconnectedState)
    restored = mobile.Pairing(owner, term)
    assert restored.nickname.text() == "Cedar"
    restored.open_saved()
    two, messages = connect(restored, {"resume": key2})
    wait_for(lambda: any("screen" in m for m in messages))
    restored.forget()
    assert not mobile.paired_files()


def test_application_quit_closes_active_share(share):
    dialog, _ = share
    client, replies = connect(dialog, dialog.secret)
    wait_for(lambda: replies)
    dialog.allow.click()
    dialog.parent()._batch_closing = True
    assert dialog.close()
    wait_for(lambda: client.state() == QAbstractSocket.SocketState.UnconnectedState)


def test_address_choice_survives_reordering_and_temporary_network_loss(share, monkeypatch):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    dialog.reject()
    lan, overlay = "192.168.50.8", "100.75.2.9"
    available = [lan, overlay]
    monkeypatch.setattr(mobile, "addresses", lambda: available)
    picker = mobile.Pairing(owner, term)
    picker.show()
    QTest.keyClick(picker.host, Qt.Key.Key_Down)
    assert picker.host.currentText() == overlay
    picker.close()
    assert not mobile.paired_files()

    for addresses, expected in [([lan], lan), ([], ""), ([lan, "10.1.2.3", overlay], overlay)]:
        available[:] = addresses
        again = mobile.Pairing(owner, term, mobile.new_device_file())
        assert again.host.currentText() == expected
        assert again.start.isEnabled() == bool(addresses)
        again.reject()


def test_address_preference_does_not_change_paired_endpoint(share, monkeypatch):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    phone, messages = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: messages)
    dialog.remember.setChecked(True)
    dialog.approve()
    path = dialog.device_file
    original = path.read_bytes()
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    other = "10.20.30.40"
    monkeypatch.setattr(mobile, "addresses", lambda: [other, "127.0.0.1"])
    again = mobile.Pairing(owner, term)
    again.show()
    assert again.host.currentText() == "127.0.0.1"
    QTest.keyClick(again.host, Qt.Key.Key_Up)
    assert again.host.currentText() == other
    again.open_saved()
    assert again.persistent and again.host.currentText() == "127.0.0.1"
    again.reject()
    assert path.read_bytes() == original
    restored = mobile.Pairing(owner, term)
    assert restored.host.currentText() == other
    restored.reject()


def test_auto_address_requires_unambiguous_matching_network():
    old = "192.168.50.30"
    lan = "192.168.50.31"
    vpn = "100.95.8.1"
    assert mobile.matching_address(old, [lan, old], lan) == old
    assert mobile.matching_address(old, [lan, vpn]) == lan
    assert mobile.matching_address(vpn, [lan], lan) is None
    assert mobile.matching_address(old, [lan, "10.0.0.9"]) is None
    assert mobile.matching_address(old, [lan, "10.0.0.9"], lan) == lan


def test_changed_address_restores_same_pairing_and_settings(share):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in m for m in frames))
    token = next(m["credential"] for m in frames if "credential" in m)
    dialog.control.click()
    path = dialog.device_file
    record = json.loads(path.read_text())
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    mobile.save_device(path, dict(record, host="127.0.0.2"))
    restored = mobile.Pairing(owner, term)
    restored.open_saved()
    assert restored.persistent and json.loads(path.read_text()) == record
    phone, frames = connect(restored, {"resume": token})
    wait_for(lambda: any(m.get("control") for m in frames))
    restored.reject()


def test_network_loss_pauses_and_recovers_listener_without_new_invite(share, monkeypatch):
    dialog, _ = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    assert dialog.advertisement is None
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("screen" in m for m in frames))
    token = next(m["credential"] for m in frames if "credential" in m)
    assert frames[-1]["computer"] == dialog.computer_name
    previous = dialog.advertisement
    port = dialog.server.serverPort()
    phone.abort()
    wait_for(lambda: dialog.phone is None)
    monkeypatch.setattr(mobile, "addresses", lambda: [])
    dialog.check_address()
    assert not dialog.server.isListening() and previous.closed.is_set()
    monkeypatch.setattr(mobile, "addresses", lambda: ["127.0.0.1"])
    dialog.check_address()
    assert dialog.server.serverPort() == port and dialog.persistent
    phone, frames = connect(dialog, {"resume": token})
    wait_for(lambda: any("screen" in m for m in frames))
    current = dialog.advertisement
    dialog.reject()
    assert current.closed.is_set() and not dialog.network_timer.isActive()


def test_tailscale_name_only_for_selected_local_node(monkeypatch):
    import mobile_discovery as discovery
    monkeypatch.setattr(discovery.Path, "is_file", lambda path: True)
    host = "100.72.3.8"
    node = {"DNSName": "Garden.example.ts.net.", "TailscaleIPs": [host]}

    def status(args, **options):
        assert args[1:] == ["status", "--json", "--peers=false"]
        return json.dumps({"Self": node}).encode()

    monkeypatch.setattr(discovery.subprocess, "check_output", status)
    assert discovery.tailscale_dns(host) == "garden.example.ts.net"
    assert not discovery.tailscale_dns("100.72.3.9")
    node["DNSName"] = "garden.example.invalid"
    assert not discovery.tailscale_dns(host)


def test_recent_phone_preferred_until_removed(share):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    dialog.reject()
    first = mobile.pairing_file()
    second = mobile.new_device_file()
    for path, name in ((first, "Oak"), (second, "Birch")):
        mobile.save_device(path, {"name": name, "hash": "b" * 64, "host": "127.0.0.1", "port": 51000})
    recent = mobile.Pairing(owner, term, second)
    recent.remember_device()
    recent.reject()
    restored = mobile.Pairing(owner, term)
    assert restored.nickname.text() == "Birch"
    restored.forget()
    assert mobile.preferred_device_file() == first


def test_toolbar_remembers_viewed_phone_without_changing_quick_start(share, monkeypatch):
    first, _ = share
    owner = first.parent()
    owner._current_active_terminal = lambda: first.terminal
    other = mobile.new_device_file()
    for path, name in ((first.device_file, "Lime"), (other, "Pear")):
        mobile.save_device(path, {"name": name, "hash": "c" * 64, "host": "127.0.0.1", "port": 51020})
    first.remember_device()
    first.populate_devices()
    next(a for a in first.device_menu.actions() if "Pear" in a.text()).trigger()
    second = next(w for w in owner.findChildren(mobile.Pairing) if w.device_file == other)
    assert second.isVisible()
    second.persistent = True
    second.close()
    with monkeypatch.context() as patch:
        patch.setattr(QApplication, "topLevelWidgets", staticmethod(lambda: [first, second]))
        mobile.show_pairing(QMainWindow(), quick_start=True)
        assert second.isVisible()
    second.open_phone(first.device_file)
    second.close()
    first.persistent = True
    first.close()
    with monkeypatch.context() as patch:
        patch.setattr(QApplication, "topLevelWidgets", staticmethod(lambda: [second, first]))
        mobile.show_pairing(owner)
        assert first.isVisible() and not second.isVisible()
    first.open_phone(other)
    first.reject()
    second.reject()
    assert mobile.preferred_device_file(quick_start=True) == first.device_file
    mobile.show_pairing(owner, quick_start=True)
    restored = next(w for w in owner.findChildren(mobile.Pairing) if w.isVisible())
    assert restored.device_file == other and not restored.server.isListening()
    restored.reject()


def idle_share(share, empty=False):
    original, writes = share
    owner, term = original.parent(), original.terminal
    original.reject()
    term._backend = None
    term.is_running = lambda: term._backend is not None
    owner._current_active_terminal = lambda: None if empty else term
    owner.terminal = None if empty else term
    owner.tab_terminals = {}
    owner.show()
    term.show()
    mobile.show_pairing(owner)
    dialog = next(w for w in QApplication.topLevelWidgets()
                  if isinstance(w, mobile.Pairing) and w.isVisible() and w.parent() is owner)
    assert not dialog.targets and not dialog.server.isListening()
    dialog.start.click()
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.click()
    dialog.approve()
    wait_for(lambda: any(m.get("waiting") for m in frames))
    assert not frames[-1]["panes"] and not frames[-1]["images"] and not frames[-1]["control"]
    assert "Orchard" not in frames[-1]["screen"]
    return dialog, term, phone, frames, writes


@pytest.mark.parametrize("empty", [False, True])
def test_start_phone_service_before_terminal_and_attach_once(share, empty):
    dialog, term, phone, frames, writes = idle_share(share, empty)
    waiting = dialog.selected
    dialog.control.click()
    dialog.close()
    phone.sendTextMessage(json.dumps({"target": waiting, "text": "before"}))
    wait_for(lambda: {"accepted": False} in frames)
    assert not writes and dialog.persistent
    term._backend = object()
    if empty:
        dialog.parent().tab_terminals = {0: [term]}
        dialog.parent().tab_widget = SimpleNamespace(tabText=lambda idx: "Apple")
        term.get_split_label = lambda: None
    dialog.refresh()
    wait_for(lambda: any(m.get("panes") for m in frames))
    assert dialog.selected != waiting and frames[-1]["control"]
    frames.clear()
    phone.sendTextMessage(json.dumps({"target": waiting, "text": "late"}))
    wait_for(lambda: {"accepted": False} in frames)
    phone.sendTextMessage(json.dumps({"target": dialog.selected, "text": "now"}))
    wait_for(lambda: writes == [b"now"])
    previous = dialog.selected
    term._backend = object()
    dialog.refresh()
    wait_for(lambda: frames[-1].get("waiting"))
    assert not dialog.targets and not frames[-1]["control"]
    phone.sendTextMessage(json.dumps({"target": previous, "text": "stale"}))
    wait_for(lambda: frames[-1].get("accepted") is False)
    assert writes == [b"now"]
    dialog.reject()


@pytest.mark.parametrize("cancel", [None, "revoke", "disconnect"])
def test_launch_from_idle_requires_authorized_project(share, tmp_path, monkeypatch, cancel):
    dialog, term, phone, frames, writes = idle_share(share, empty=cancel is not None)
    owner = dialog.parent()
    owner._window_cwd = str(tmp_path)
    launched = []
    owner.active_terminal = None
    owner.tab_widget = SimpleNamespace(currentWidget=lambda: None, tabText=lambda i: "Garden")
    child = QWidget(owner)
    child._cleaned_up = False
    child._backend = None
    child._screen_lock = threading.Lock()
    child.screen = SimpleNamespace(display=["Fern"])
    child.get_split_label = lambda: None
    child.is_running = lambda: child._backend is not None
    child.is_starting = lambda: cancel is not None
    owner._owns_terminal = lambda item: item in (term, child)

    def add_tab(**kwargs):
        owner.tab_terminals[1] = [child]
        return 1

    def start(command, cwd):
        launched.append((command, cwd))
        child._backend = object()

    owner._add_new_tab = add_tab
    child.start_process = start
    monkeypatch.setattr("dialogs.get_terminal_shell", lambda: "test-shell")
    request = {"target": dialog.selected, "launch": "shell", "project": str(tmp_path)}
    phone.sendTextMessage(json.dumps(request))
    wait_for(lambda: {"accepted": False} in frames)
    dialog.control.click()
    dialog.launch.click()
    wait_for(lambda: any(f.get("projects") for f in frames))
    assert not launched and not writes
    request["project"] = frames[-1]["projects"][0]["id"]
    phone.sendTextMessage(json.dumps(request))
    if cancel:
        wait_for(lambda: dialog.pending_launch is not None)
        if cancel == "revoke":
            dialog.launch.setChecked(False)
        else:
            phone.abort()
            wait_for(lambda: dialog.phone is None)
        child.is_starting = lambda: False
        dialog.check_launch()
        dialog.refresh()
        assert not dialog.targets and not dialog.pending_launch
        assert not any(f.get("created") for f in frames)
        dialog.reject()
        return
    wait_for(lambda: any(f.get("created") for f in frames))
    assert launched == [(["test-shell"], str(tmp_path.resolve()))]
    assert any(mobile.label("手机新建终端", "Terminal created from phone") in row for row in mobile._share_history)
    assert all(str(tmp_path) not in row and "test-shell" not in row for row in mobile._share_history)
    assert dialog.terminal is child and dialog.selected == dialog.primary
    assert any(f.get("screen") == "Fern" and f["control"] for f in frames)
    dialog.reject()


def test_first_pane_started_during_scope_change_is_not_listed_twice(share):
    dialog, term, phone, frames, _ = idle_share(share, empty=True)
    owner = dialog.parent()
    owner.tab_terminals = {0: [term]}
    owner.tab_widget = SimpleNamespace(tabText=lambda _: "Seedlings")
    term.get_split_label = lambda: None
    term._backend = object()
    dialog.multiple.click()
    dialog.refresh()
    assert len(dialog.targets) == 1
    assert dialog.selected == dialog.primary
    wait_for(lambda: frames[-1].get("panes"))
    assert len(frames[-1]["panes"]) == 1
    phone.close()
    dialog.reject()


def test_waiting_share_does_not_follow_focus_or_capture_other_tabs(share):
    dialog, term, phone, frames, writes = idle_share(share)
    owner = dialog.parent()
    other = QWidget(owner)
    other._backend = object()
    other._cleaned_up = False
    other.is_running = lambda: True
    owner._owns_terminal = lambda item: item in (term, other)
    owner._current_active_terminal = lambda: other
    owner.terminal = other
    owner.tab_terminals = {0: [term], 1: [other]}
    owner.tab_widget = SimpleNamespace(tabText=lambda idx: str(idx))
    term.get_split_label = lambda: None
    dialog.refresh()
    assert not dialog.targets and frames[-1].get("waiting")
    term._backend = object()
    dialog.refresh()
    wait_for(lambda: frames[-1].get("panes"))
    assert len(dialog.targets) == 1 and dialog.targets[dialog.primary][1] is term
    assert not writes
    phone.close()
    dialog.reject()


def test_waiting_share_keeps_one_id_when_only_one_of_two_new_panes_survives(share):
    dialog, term, phone, frames, _ = idle_share(share, empty=True)
    owner = dialog.parent()
    other = QWidget(owner)
    owner._owns_terminal = lambda item: item in (term, other)
    owner.tab_widget = SimpleNamespace(tabText=lambda idx: str(idx))
    owner.tab_terminals = {0: [term, other]}
    for pane in (term, other):
        pane._backend = object()
        pane._cleaned_up = False
        pane.is_running = lambda: True
        pane.get_split_label = lambda: None
        pane.screen = SimpleNamespace(display=["Orchard"])
        pane._screen_lock = threading.Lock()
    dialog.multiple.click()
    wait_for(lambda: len(frames[-1].get("panes", [])) == 2)
    first_id = dialog.selected
    owner.tab_terminals = {0: [term]}
    other._cleaned_up = True
    dialog.refresh()
    assert list(dialog.targets) == [first_id]
    assert dialog.selected == first_id
    phone.close()
    dialog.reject()


def test_toolbar_resumes_recent_phone_in_background_and_reopens_management(share):
    dialog, term, phone, frames, _ = idle_share(share, empty=True)
    owner, path = dialog.parent(), dialog.device_file
    token = next(frame["credential"] for frame in frames if "credential" in frame)
    dialog.control.click()
    saved = dialog.settings()
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    mobile.save_device(mobile.new_device_file(), {"name": "Oak"})
    mobile.show_pairing(owner, quick_start=True)
    active = next(w for w in owner.findChildren(mobile.Pairing) if w.persistent)
    assert active.device_file == path and active.settings() == saved
    assert not active.isVisible() and not active.sharing_badge.isHidden()
    client, replies = connect(active, {"resume": token, "v": 2})
    wait_for(lambda: any(frame.get("waiting") for frame in replies))
    mobile.show_pairing(owner, quick_start=True)
    assert active.isVisible() and not active.sharing_badge.isHidden()
    assert sum(w.server.isListening() for w in owner.findChildren(mobile.Pairing)) == 1
    active.close_button.click()
    wait_for(lambda: client.state() == QAbstractSocket.SocketState.UnconnectedState)
    mobile.show_pairing(owner)
    manager = next(w for w in owner.findChildren(mobile.Pairing) if w.isVisible())
    assert not manager.server.isListening()
    manager.reject()


@pytest.mark.parametrize("case", ["unpaired", "ambiguous", "removed", "offline", "legacy"])
def test_toolbar_only_starts_with_unambiguous_reachable_pairing(share, monkeypatch, case):
    dialog, term, phone, frames, _ = idle_share(share)
    owner, path = dialog.parent(), dialog.device_file
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    recent = path.with_name("last-device.json")
    if case == "unpaired":
        path.unlink()
    elif case == "ambiguous":
        recent.unlink()
        mobile.save_device(mobile.new_device_file(), {"name": "Maple"})
    elif case == "removed":
        mobile.save_device(recent, {"file": "phone-removed.json"})
    elif case == "offline":
        monkeypatch.setattr(mobile, "addresses", lambda: [])
    else:
        recent.unlink()
    mobile.show_pairing(owner, quick_start=True)
    current = next(w for w in owner.findChildren(mobile.Pairing) if w.isVisible() or w.persistent)
    assert current.server.isListening() == (case == "legacy")
    assert current.isVisible() == (case != "legacy")
    current.reject()


def test_saved_folders_are_scoped_removable_and_pruned(share, tmp_path):
    dialog, term, phone, frames, _ = idle_share(share)
    owner = dialog.parent()
    paths = [tmp_path / name for name in ("Mint", "Sage", "Fern")]
    for path in paths:
        path.mkdir()
    term.get_cwd = lambda: str(paths[0])
    dialog.control.click()
    dialog.launch.click()
    dialog.add_project(paths[1])
    dialog.add_project(paths[2])
    dialog.remove_folder.click()
    dialog.reject()
    paths[1].rmdir()
    term.get_cwd = lambda: str(paths[2])
    restored = mobile.Pairing(owner, term)
    assert list(restored.projects.values()) == [paths[0].resolve()]
    assert json.loads(restored.device_file.read_text())["projects"] == [str(paths[0].resolve())]
    restored.remove_folder.click()
    restored.launch.click()
    restored.launch.click()
    assert not restored.projects
    assert json.loads(restored.device_file.read_text())["projects"] == []
    restored.start.click()
    assert restored.saved_projects is None and not restored.projects
    restored.reject()


def test_startup_is_opt_in_and_recovers_network_without_duplicate_listener(share, monkeypatch):
    dialog, term, phone, frames, _ = idle_share(share)
    owner, path = dialog.parent(), dialog.device_file
    token = next(frame["credential"] for frame in frames if "credential" in frame)
    owner.phone_btn = QPushButton(owner)
    assert not dialog.autostart.isChecked()
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    mobile.start_saved_shares(owner)
    assert not mobile.sharing_windows()
    settings = mobile.Pairing(owner, term)
    settings.autostart.click()
    settings.reject()
    monkeypatch.setattr(mobile, "addresses", lambda: [])
    mobile.start_saved_shares(owner)
    active, = mobile.sharing_windows()
    assert active.device_file == path and active.connection_state() == "offline"
    assert active.state_label() in owner.phone_btn.toolTip()
    offline_icon = owner.phone_btn.icon().pixmap(16, 16).toImage()
    assert active.network_timer.isActive() and not active.isVisible()
    assert active.state_label() in active.sharing_badge.toolTip()
    mobile.start_saved_shares(owner)
    assert mobile.sharing_windows() == [active] and not active.isVisible()
    monkeypatch.setattr(mobile, "addresses", lambda: ["127.0.0.1"])
    active.check_address()
    assert active.connection_state() == "waiting" and active.state_label() in active.sharing_badge.toolTip()
    assert active.state_label() in owner.phone_btn.toolTip()
    assert offline_icon != owner.phone_btn.icon().pixmap(16, 16).toImage()
    client, replies = connect(active, {"resume": token, "v": 2})
    wait_for(lambda: active.approved)
    assert active.connection_state() == "connected" and active.state_label() in active.sharing_badge.toolTip()
    assert active.summary() in owner.phone_btn.toolTip()
    connected = owner.statusBar().currentMessage()
    assert active.phone_name() in connected
    client.abort()
    wait_for(lambda: active.phone is None)
    assert connected != owner.statusBar().currentMessage()
    active.autostart.click()
    active.reject()
    mobile.start_saved_shares(owner)
    assert not mobile.sharing_windows()


def test_bad_startup_record_does_not_block_another_phone(share, monkeypatch):
    dialog, term, phone, frames, _ = idle_share(share)
    owner = dialog.parent()
    dialog.autostart.click()
    record = json.loads(dialog.device_file.read_text())
    del record["port"]
    other = mobile.new_device_file()
    mobile.save_device(other, record)
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    monkeypatch.setattr(mobile, "addresses", lambda: [])
    mobile.start_saved_shares(owner)
    active, = mobile.sharing_windows()
    assert active.device_file != other and not active.server.isListening()
    active.reject()


def test_quick_menu_launch_permission_and_stop(share, tmp_path):
    dialog, term, phone, frames, _ = idle_share(share)
    owner = dialog.parent()
    term.get_cwd = lambda: str(tmp_path)
    dialog.hide_sharing()
    menu = mobile.phone_menu(owner)
    control, launch = [a for a in menu.actions() if a.objectName() in ("phoneControlPermission", "phoneLaunchPermission")]
    assert not launch.isEnabled()
    control.trigger()
    menu = mobile.phone_menu(owner)
    control, launch = [a for a in menu.actions() if a.objectName() in ("phoneControlPermission", "phoneLaunchPermission")]
    launch.trigger()
    wait_for(lambda: frames[-1].get("projects"))
    control.trigger()
    wait_for(lambda: not frames[-1].get("projects"))
    assert not dialog.launch.isChecked()
    stop = next(a for a in menu.actions() if a.text() == dialog.close_button.text())
    stop.trigger()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert not mobile.sharing_windows()


def test_active_share_survives_host_close_and_waits_after_last_pane(share):
    dialog, writes = share
    original = dialog.parent()
    other = QMainWindow()
    pane = QWidget(other)
    pane._backend = object()
    pane._cleaned_up = False
    pane.is_running = lambda: True
    pane.get_split_label = lambda: None
    pane._screen_lock = threading.Lock()
    pane.screen = SimpleNamespace(display=["Meadow"])
    other._owns_terminal = lambda item: item is pane
    other.tab_terminals = {0: [pane]}
    other.tab_widget = SimpleNamespace(tabText=lambda _: "Grass")
    try:
        dialog.multiple.click()
        phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
        wait_for(lambda: frames)
        dialog.remember.click()
        dialog.approve()
        wait_for(lambda: len(frames[-1].get("panes", [])) == 2)
        key = frames[-1]["panes"][1]["id"]
        phone.sendTextMessage(json.dumps({"select": key}))
        wait_for(lambda: frames[-1].get("screen") == "Meadow")
        dialog.hide_sharing()
        dialog.duration.setCurrentIndex(1)
        dialog.monotonic_end = time.monotonic() + 120
        dialog.refresh()
        port = dialog.server.serverPort()
        previous_badge = dialog.sharing_badge
        previous_badge.click()
        wait_for(previous_badge.popup.isVisible)
        original._closing_in_progress = True
        mobile.release_phone_window(original)
        assert previous_badge.isHidden() and not previous_badge.popup.isVisible()
        assert not previous_badge.rows
        assert dialog.parent() is other and not dialog.isVisible()
        assert dialog.sharing_badge.parent() is other.statusBar()
        assert dialog.expiry_prompt.parent() is other.statusBar()
        dialog.expiry_prompt.findChildren(QPushButton)[0].click()
        assert dialog.expiry_prompt is None and dialog.remaining_seconds() > 1000
        assert dialog.selected == key and list(dialog.targets) == [key]
        pane._cleaned_up = True
        dialog.refresh()
        wait_for(lambda: frames[-1].get("waiting"))
        assert dialog.server.serverPort() == port and not writes
        other._closing_in_progress = True
        mobile.release_phone_window(other)
        assert not dialog.server.isListening()
    finally:
        other.deleteLater()


def test_new_process_sharing_is_opt_in_and_revocable(share):
    dialog, _ = share
    owner = dialog.parent()
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.click()
    dialog.approve()
    original = dialog.primary
    panes = [dialog.terminal]
    owner._owns_terminal = lambda item: item in panes

    def start(program, remote=False, from_phone=False):
        pane = QWidget(owner)
        panes.append(pane)
        pane._owner_window = owner
        pane._backend = object()
        pane._cleaned_up = False
        pane._phone_created = from_phone
        pane._ssh_recovery = object() if remote else None
        pane.is_running = lambda: True
        pane._process_start_token = ([program], None, ())
        mobile.terminal_started(pane)
        return pane

    start("shell")
    assert len(dialog.targets) == 1 and not dialog.follow_ssh.isEnabled()
    dialog.follow.click()
    start("ssh")
    start("shell", remote=True)
    start("shell", from_phone=True)
    local = start("shell")
    mobile.terminal_started(local)
    assert len(dialog.targets) == 2
    dialog.follow_ssh.click()
    start("ssh.exe")
    start("shell", remote=True)
    assert len(dialog.targets) == 4 and dialog.selected == original
    dialog.follow_ssh.click()
    assert len(dialog.targets) == 2
    dialog.follow.click()
    assert list(dialog.targets) == [original] and not dialog.followed
    dialog.follow.click()
    dialog.follow_ssh.click()
    assert json.loads(dialog.device_file.read_text())["follow_ssh"]
    dialog.reject()
    restored = mobile.Pairing(owner, panes[0])
    assert restored.follow.isChecked() and restored.follow_ssh.isChecked()
    restored.start.click()
    assert not restored.follow.isChecked() and not restored.follow_ssh.isChecked()
    restored.reject()


def test_resume_matches_only_live_authorized_process_after_listener_restart(share):
    dialog, writes = share
    owner, term = dialog.parent(), dialog.terminal
    term._backend = SimpleNamespace()
    dialog.targets[dialog.primary] = (owner, term, term._backend)
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.click()
    dialog.approve()
    wait_for(lambda: frames[-1].get("session"))
    login = {"resume": next(f["credential"] for f in frames if "credential" in f),
             "lastPane": frames[-1]["session"]}
    old = dialog.primary
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    for replacement in (False, True):
        if replacement:
            term._backend = SimpleNamespace()
        again = mobile.Pairing(owner, term)
        again.open_saved()
        phone, frames = connect(again, login)
        wait_for(lambda: frames)
        assert frames[-1]["target"] != old
        if replacement:
            assert frames[-1]["waiting"] and "Orchard" not in frames[-1]["screen"]
            assert frames[-1]["missingSession"]
            phone.sendTextMessage(json.dumps({"select": again.primary}))
            wait_for(lambda: frames[-1].get("session"))
            assert frames[-1]["session"] != login["lastPane"]
            assert "missingSession" not in frames[-1]
        else:
            assert frames[-1]["session"] == login["lastPane"]
        again.reject()
        wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert not writes


def test_pause_and_stop_every_phone_preserves_permissions(share, tmp_path):
    first, writes = share
    owner = first.parent()
    second = mobile.Pairing(owner, first.terminal, mobile.new_device_file())
    second.start.click()
    clients = []
    for dialog in (first, second):
        phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
        wait_for(lambda: frames)
        dialog.remember.click()
        dialog.approve()
        dialog.control.click()
        dialog.launch.click()
        dialog.add_project(tmp_path)
        dialog.refresh()
        wait_for(lambda: frames[-1].get("projects"))
        clients.append((phone, frames, dialog, frames[-1]["projects"][0]["id"]))

    def trigger(name):
        menu = mobile.phone_menu(owner)
        next(a for a in menu.actions() if a.objectName() == name).trigger()

    try:
        trigger("phonePauseAll")
        for phone, frames, dialog, project in clients:
            wait_for(lambda: frames[-1].get("paused"))
            assert not frames[-1]["control"] and not frames[-1]["projects"] and not frames[-1]["images"]
            assert "Orchard" in frames[-1]["screen"]
            assert dialog.control.isChecked() and dialog.launch.isChecked()
            for action in ({"text": "no"}, {"key": "return"}, {"paste": "blocked"},
                           {"launch": "shell", "project": project}, None):
                frames.clear()
                if action:
                    phone.sendTextMessage(json.dumps(dict(action, target=dialog.selected)))
                else:
                    phone.sendBinaryMessage(dialog.selected.encode() + b"photo")
                wait_for(lambda: any(f.get("accepted") is False for f in frames))
        assert not writes
        second.control.click()
        trigger("phonePauseAll")
        wait_for(lambda: clients[0][1][-1].get("control"))
        assert not second.control.isChecked() and not second.launch.isChecked()
        trigger("phoneStopAll")
        wait_for(lambda: all(c.state() == QAbstractSocket.SocketState.UnconnectedState for c, *_ in clients))
        assert not mobile.sharing_windows() and len(mobile.paired_files()) == 2
    finally:
        mobile.pause_phone_control(False)


@pytest.mark.parametrize("include_ssh", [False, True])
def test_idle_pane_ssh_requires_opt_in_and_can_be_removed(share, include_ssh):
    dialog, term, phone, frames, _ = idle_share(share)
    dialog.follow.click()
    if include_ssh:
        dialog.follow_ssh.click()
    term._owner_window = dialog.parent()
    term._backend = object()
    term._ssh_recovery = object()
    mobile.terminal_started(term)
    dialog.refresh()
    assert bool(dialog.targets) == include_ssh
    if include_ssh:
        dialog.follow_ssh.click()
        assert not dialog.targets
    else:
        dialog.follow_ssh.click()
        assert not dialog.targets
    dialog.reject()


def test_permission_save_failure_visible_in_invoking_window(share, monkeypatch):
    dialog, term, phone, frames, _ = idle_share(share)
    dialog.hide_sharing()
    other = QMainWindow()
    try:
        def denied(*args):
            raise OSError("Read-only test storage")

        monkeypatch.setattr(mobile, "save_device", denied)
        menu = mobile.phone_menu(other)
        next(a for a in menu.actions() if a.isCheckable()).trigger()
        assert dialog.control.isChecked() and not dialog.isVisible()
        assert other.statusBar().currentMessage() == dialog.settings_warning.text() != ""
        assert dialog.parent().statusBar().currentMessage() == dialog.settings_warning.text()
    finally:
        dialog.reject()
        other.deleteLater()


def test_locate_requires_current_authorized_pane_and_does_not_type(share, monkeypatch):
    from window_navigator import WindowNavigatorPanel
    dialog, writes = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    owner, term = dialog.parent(), dialog.terminal
    term.get_split_label = lambda: None
    owner.tab_terminals = {1: [term]}
    owner.tab_widget = SimpleNamespace(tabText=lambda _: "Nursery")
    clicks = []
    owner._focus_terminal_tab = lambda idx, preferred: clicks.append((idx, preferred))
    monkeypatch.setattr(WindowNavigatorPanel, "_activate_window", lambda win: clicks.append(win))

    def request(key, ok):
        frames.clear()
        phone.sendTextMessage(json.dumps({"locate": key}))
        wait_for(lambda: any(f.get("located") is ok for f in frames))

    request(dialog.selected, False)
    dialog.control.click()
    request("old", False)
    try:
        mobile.pause_phone_control(True)
        request(dialog.selected, False)
    finally:
        mobile.pause_phone_control(False)
    assert not clicks
    request(dialog.selected, True)
    assert clicks == [(1, term), owner] and not writes
    assert term.findChild(QWidget, "phoneLocation") is not None
    request(dialog.selected, False)
    wait_for(lambda: term.findChild(QWidget, "phoneLocation") is None)


def test_live_latency_and_pane_counts_clear_after_disconnect(share):
    dialog, _ = share
    owner = dialog.parent()
    owner.phone_btn = QPushButton(owner)
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.click()
    dialog.approve()
    wait_for(lambda: dialog.latency_ms is not None)
    assert owner.phone_btn.property("connectedPhones") == 1
    assert dialog.summary() in owner.phone_btn.toolTip()
    assert " ms" in owner.phone_btn.toolTip() and dialog.probe_timer.isActive()
    dialog.measure_latency()
    dialog.receive_pong(dialog.phone, 850, b"old-pong")
    assert dialog.probe is not None
    dialog.receive_pong(dialog.phone, 850, dialog.probe)
    assert "850 ms" in owner.phone_btn.toolTip()
    assert "850 ms" in dialog.sharing_badge.toolTip()
    assert "850 ms" in dialog.sharing_badge.accessibleName()
    dialog.terminal._cleaned_up = True
    dialog.refresh()
    assert mobile.label("0 个窗格", "0 panes") in owner.phone_btn.toolTip()
    phone.abort()
    wait_for(lambda: dialog.phone is None)
    assert " ms" not in owner.phone_btn.toolTip()
    assert " ms" not in dialog.sharing_badge.toolTip()
    assert owner.phone_btn.property("connectedPhones") == 0
    assert not dialog.probe_timer.isActive()


def test_global_controls_without_toolbar_and_in_management_window(share):
    dialog, _ = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    dialog.control.click()
    terminal_menu = mobile.management_menu(dialog.parent(), dialog.parent())
    try:
        for menu, paused in [(terminal_menu, True), (dialog.all_devices.menu(), False)]:
            menu.aboutToShow.emit()
            next(a for a in menu.actions() if a.objectName() == "phonePauseAll").trigger()
            assert mobile.controls_paused() is paused
        next(a for a in menu.actions() if a.objectName() == "phoneStopAll").trigger()
        assert not mobile.sharing_windows()
    finally:
        mobile.pause_phone_control(False)


def test_failed_revocation_never_silently_reopens_old_grants(share, monkeypatch):
    dialog, term, phone, frames, _ = idle_share(share)
    owner = dialog.parent()
    dialog.autostart.click()
    dialog.control.click()
    with monkeypatch.context() as context:
        def denied(*args):
            raise OSError("Temporary storage failure")

        context.setattr(mobile, "save_device", denied)
        dialog.control.click()
        assert not dialog.control.isChecked()
        dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    mobile._pending_reviews.clear()  # Simulate a fresh process.
    mobile.start_saved_shares(owner)
    assert not mobile.sharing_windows()
    mobile.show_pairing(owner, quick_start=True)
    again = next(w for w in owner.findChildren(mobile.Pairing) if w.isVisible())
    assert not again.server.isListening() and not again.control.isChecked()
    assert not again.autostart.isChecked()
    again.retry_save.click()
    assert not json.loads(again.device_file.read_text())["settings"]["control"]
    again.reject()


def test_transient_permission_failure_retries_latest_settings(share, monkeypatch):
    dialog, term, phone, frames, _ = idle_share(share)
    dialog.control.click()
    original = mobile.save_device
    calls = []

    def flaky(path, record):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("Busy")
        original(path, record)

    monkeypatch.setattr(mobile, "save_device", flaky)
    dialog.control.click()
    assert dialog.retry_timer.isActive() and mobile.requires_review(dialog.device_file)
    wait_for(lambda: dialog.settings_warning.isHidden())
    assert not mobile.requires_review(dialog.device_file)
    assert not json.loads(dialog.device_file.read_text())["settings"]["control"]
    dialog.reject()


def test_pane_grouping_distinguishes_same_named_projects(share, tmp_path):
    dialog, _ = share
    term = dialog.terminal
    term._working_dir = tmp_path / "North" / "Orchard"
    first = dialog.pane_info(dialog.primary)
    term._working_dir = tmp_path / "South" / "Orchard"
    second = dialog.pane_info(dialog.primary)
    assert first["project"] == second["project"] == "Orchard"
    assert first["windowID"] == second["windowID"]
    assert first["projectID"] != second["projectID"]
    assert str(tmp_path) not in json.dumps(first)


def test_lock_policy_independent_of_manual_pause_and_stop(share, monkeypatch):
    dialog, _ = share
    owner = dialog.parent()
    monitor = mobile.lock_monitor()
    monkeypatch.setattr(monitor, "poll", lambda: monitor.update(False))
    assert monitor.mode == "keep" and not monitor.timer.isActive()
    menu = mobile.phone_menu(owner)
    policy = menu.findChild(mobile.QMenu, "phoneLockPolicy")
    try:
        assert policy.actions()[0].isChecked()
        policy.actions()[1].trigger()
        assert mobile.safety_store().value("lockPolicy") == "pause"
        assert not mobile.controls_paused()
        monitor.update(True)
        assert mobile.controls_paused() and dialog.server.isListening()
        monitor.update(False)
        assert not mobile.controls_paused()
        mobile.pause_phone_control(True)
        monitor.update(True)
        monitor.update(False)
        assert mobile.controls_paused()
        mobile.pause_phone_control(False)
        monitor.update(None)
        assert mobile.controls_paused()
        monitor.update(False)
        policy.actions()[2].trigger()
        monitor.update(True)
        assert not dialog.server.isListening()
        monitor.update(False)
        assert not dialog.server.isListening()
    finally:
        mobile.set_lock_policy(owner, "keep")
        mobile.pause_phone_control(False)


def test_locked_phone_read_only_then_stop_blocks_startup(share, monkeypatch):
    dialog, writes = share
    owner = dialog.parent()
    owner._current_active_terminal = lambda: dialog.terminal
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.click()
    dialog.approve()
    dialog.control.click()
    dialog.autostart.click()
    wait_for(lambda: frames[-1].get("control"))
    monitor = mobile.lock_monitor()
    monkeypatch.setattr(monitor, "poll", lambda: monitor.update(True))
    try:
        mobile.set_lock_policy(owner, "pause")
        wait_for(lambda: frames[-1].get("paused"))
        assert not frames[-1]["control"] and "Orchard" in frames[-1]["screen"]
        phone.sendTextMessage(json.dumps({"text": "blocked", "target": dialog.selected}))
        wait_for(lambda: any(f.get("accepted") is False for f in frames))
        assert not writes
        monitor.update(False)
        wait_for(lambda: frames[-1].get("control"))
        mobile.set_lock_policy(owner, "stop")
        wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
        mobile.start_saved_shares(owner)
        assert not mobile.sharing_windows()
        monitor.update(False)
        assert not mobile.sharing_windows()
    finally:
        mobile.set_lock_policy(owner, "keep")


def test_failed_forget_cannot_autostart(share, monkeypatch):
    dialog, term, phone, frames, _ = idle_share(share)
    dialog.autostart.click()
    owner, path = dialog.parent(), dialog.device_file
    with monkeypatch.context() as context:
        def deny(*args, **kwargs):
            raise PermissionError("Read only")

        context.setattr(mobile.Path, "unlink", deny)
        dialog.forget()
    assert path.exists() and mobile.requires_review(path)
    mobile.start_saved_shares(owner)
    assert not mobile.sharing_windows()


def test_dual_storage_failure_warns_and_blocks_in_process(share, monkeypatch):
    dialog, term, phone, frames, _ = idle_share(share)
    dialog.control.click()

    def denied(*args):
        raise OSError("Read only")

    store = mobile.safety_store()
    monkeypatch.setattr(store, "status", lambda: mobile.QSettings.Status.AccessError)
    monkeypatch.setattr(store, "setValue", lambda *args: None)
    monkeypatch.setattr(mobile, "safety_store", lambda: store)
    monkeypatch.setattr(mobile, "save_device", denied)
    dialog.control.click()
    assert mobile.label("重启前", "before restarting") in dialog.settings_warning.text()
    assert mobile.review_key(dialog.device_file) in mobile._pending_reviews
    for _ in range(3):
        dialog.save_settings()
    assert not dialog.retry_timer.isActive() and not dialog.retry_save.isHidden()
    dialog.reject()


def test_windows_desktop_probe_closes_handles_and_detects_secure_desktop(share, monkeypatch):
    import ctypes
    import mobile_lock

    closed = []
    name = "Default"

    def read_name(handle, kind, buffer, size, count):
        buffer.value = name
        return True

    api = SimpleNamespace(OpenInputDesktop=lambda *_: 123, CloseDesktop=lambda h: closed.append(h.value),
                          GetUserObjectInformationW=read_name)
    monkeypatch.setattr(mobile_lock, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: api, raising=False)
    assert mobile_lock.native_locked() is False
    name = "Winlogon"
    assert mobile_lock.native_locked() is True
    api.GetUserObjectInformationW = lambda *_: False
    assert mobile_lock.native_locked() is None
    assert closed == [123] * 3


@pytest.mark.parametrize(("hint", "locked"), [("yes", True), ("no", False), ("unknown", None)])
@pytest.mark.skipif(os.name == "nt", reason="requires a POSIX shell fixture")
def test_linux_lock_probe_async(share, monkeypatch, hint, locked):
    import mobile_lock

    # Keep the real asynchronous process, signals and deadline. Avoid launching
    # a newly written executable from the temporary directory on macOS.
    class Probe(mobile_lock.QProcess):
        def start(self, program, args):
            assert program == "loginctl" and args[0] == "show-session"
            assert args[-2:] == ["--property=LockedHint", "--value"]
            super().start("/bin/sh", ["-c", 'echo "$1"', "probe", hint])

    monkeypatch.setattr(mobile_lock, "QProcess", Probe)
    monkeypatch.setattr(mobile_lock, "sys", SimpleNamespace(platform="linux"))
    monitor = mobile.LockMonitor(share[0])
    monitor.configure("pause")
    assert monitor.pending and monitor.locked is None
    wait_for(lambda: not monitor.pending)
    assert monitor.locked is locked
    monitor.configure("keep")
    assert not monitor.timer.isActive() and monitor.locked is False


def test_lock_probe_runs_only_while_sharing_and_resamples(share, monkeypatch):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    monitor = mobile.lock_monitor()
    calls = []

    def sample():
        calls.append(True)
        monitor.update(len(calls) > 1)

    monkeypatch.setattr(monitor, "poll", sample)
    dialog.reject()
    try:
        mobile.set_lock_policy(owner, "stop")
        mobile.start_saved_shares(owner)
        assert not monitor.timer.isActive() and not calls
        first = mobile.Pairing(owner, term)
        first.listen()
        assert first.server.isListening() and len(calls) == 1
        first.reject()
        wait_for(lambda: not monitor.timer.isActive())
        assert len(calls) == 1
        second = mobile.Pairing(owner, term)
        second.listen()
        assert not second.server.isListening() and len(calls) == 2
        second.reject()
    finally:
        mobile.set_lock_policy(owner, "keep")


def test_async_lock_check_cannot_start_cancelled_invitation(share, monkeypatch):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    monitor = mobile.lock_monitor()
    dialog.reject()
    monkeypatch.setattr(monitor, "poll", lambda: None)
    try:
        mobile.set_lock_policy(owner, "stop")
        pending = mobile.Pairing(owner, term)
        pending.listen()
        assert monitor.pending and not pending.server.isListening()
        pending.reject()
        monitor.update(False)
        assert not pending.server.isListening()
    finally:
        mobile.set_lock_policy(owner, "keep")


def test_stop_all_cancels_queued_quick_start(share, monkeypatch):
    dialog, _ = share
    owner = dialog.parent()
    monitor = mobile.lock_monitor()
    dialog.reject()
    monkeypatch.setattr(monitor, "poll", lambda: None)
    try:
        mobile.set_lock_policy(owner, "pause")
        mobile.show_pairing(owner, quick_start=True)
        assert monitor.pending
        mobile.stop_all_shares()
        monitor.update(False)
        assert not mobile.sharing_windows()
        assert not any(w.isVisible() for w in owner.findChildren(mobile.Pairing))
    finally:
        mobile.set_lock_policy(owner, "keep")


def test_opt_in_pairing_diagnostic_does_not_expose_session(share):
    dialog, _, original, _, writes = idle_share(share)
    wrong, replies = connect(dialog, {"resume": "stale", "diagnose": "1"})
    wait_for(lambda: wrong.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert replies == [{"pairingRejected": True}]
    assert original.state() == QAbstractSocket.SocketState.ConnectedState
    assert dialog.approved and not writes


def test_unread_is_independent_for_each_phone_and_revision(share):
    dialog, _ = share
    term = dialog.terminal
    other = mobile.Pairing(dialog.parent(), term, mobile.new_device_file())
    for window in (dialog, other):
        window.selected = "elsewhere"
        window.sync_watches()
    term._output_revision = 1
    assert dialog.pane_info(dialog.primary)["unread"] == "1"
    dialog.selected = dialog.primary
    assert dialog.pane_info(dialog.primary)["unread"] == "0"
    assert other.pane_info(other.primary)["unread"] == "1"
    term._shell_command_state = "done"
    assert dialog.pane_state(dialog.primary) == "done"
    term._last_interaction_sig = "question"
    assert dialog.pane_state(dialog.primary) == "waiting"
    other.reject()


@pytest.mark.parametrize("minutes", [30, 60, 240])
def test_duration_covers_reconnect_heartbeat_and_sleep(share, minutes):
    dialog, writes = share
    assert dialog.duration.currentData() == 0
    dialog.duration.setCurrentIndex(dialog.duration.findData(minutes))
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.click()
    dialog.approve()
    dialog.control.click()
    wait_for(lambda: any("credential" in frame for frame in frames))
    token = next(frame["credential"] for frame in frames if "credential" in frame)
    end = dialog.expires_at
    assert abs(end - time.time() - 60 * minutes) < 3
    client.abort()
    wait_for(lambda: dialog.phone is None)
    again, replies = connect(dialog, {"resume": token})
    wait_for(lambda: any(row.get("control") for row in replies))
    again.sendTextMessage('{"ping":true}')
    wait_for(lambda: any(row.get("pong") for row in replies))
    assert dialog.expires_at == end
    owner, term, path = dialog.parent(), dialog.terminal, dialog.device_file
    dialog.expires_at = time.time() - 1  # wall time elapsed while asleep
    assert not dialog.can_control(dialog.phone, dialog.selected)
    again.sendTextMessage(json.dumps({"target": dialog.selected, "text": "blocked"}))
    wait_for(lambda: again.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert not writes and not mobile.sharing_windows()
    assert any(mobile.label("共享已到期", "Sharing expired") in row for row in mobile._share_history)
    restored = mobile.Pairing(owner, term, path)
    assert restored.duration.currentData() == minutes
    restored.open_saved()
    assert restored.persistent and restored.expires_at > time.time()
    restored.monotonic_end = time.monotonic() - 1
    restored.refresh()
    assert not restored.server.isListening()
    assert path.exists()


def test_history_has_no_terminal_content_and_can_be_cleared(share):
    dialog, writes = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    dialog.control.click()
    dialog.duration.setCurrentIndex(1)
    assert dialog.expires_at
    dialog.duration.setCurrentIndex(0)
    assert not dialog.expired() and dialog.expires_at is None
    phone.sendTextMessage(json.dumps({"target": dialog.selected, "text": "note-73"}))
    wait_for(lambda: writes)
    assert any(dialog.control.text() in row for row in mobile._share_history)
    assert all("note-73" not in row and "Orchard" not in row for row in mobile._share_history)
    report = mobile.connection_report()
    assert dialog.connection_id in report and "connected" in report
    assert all(value not in report for value in ("note-73", "Orchard", "127.0.0.1", dialog.phone_name()))
    for i in range(101):
        dialog.control.toggle()
    history = mobile.show_share_history(dialog.parent())
    assert history.findChild(mobile.QListWidget).count() == 100
    history.findChild(QPushButton).click()
    assert not mobile._share_history and not mobile._connection_events
    history.close()
    # The permission toggles queue a burst of TLS frames. Keep the simulated
    # phone alive until Qt finishes reading the final frame and closing.
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert frames[-1].get("shareEnded") == "stopped"


@pytest.mark.parametrize("reason", ["expired", "stopped", "revoked"])
def test_phone_receives_share_end_before_close(share, reason):
    dialog, term, phone, frames, writes = idle_share(share)
    dialog.duration.setCurrentIndex(1)
    dialog.refresh()
    wait_for(lambda: any("remaining" in row for row in frames))
    info = next(row for row in frames if "remaining" in row)
    assert 1795 < info["remaining"] <= 1800
    assert info["shareDeadline"] == dialog.expires_at
    if reason == "expired":
        dialog.monotonic_end = time.monotonic() - 1
        dialog.refresh()
    elif reason == "stopped":
        dialog.reject()
    else:
        dialog.forget()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert frames[-1] == {"shareEnded": reason}
    assert not writes


def test_overview_single_phone_read_only_independent_and_reconnects(share, tmp_path):
    first, writes = share
    owner = first.parent()
    first.nickname.setText("Birch")
    first.terminal._working_dir = str(tmp_path / "Meadow")
    second = mobile.Pairing(owner, first.terminal, mobile.new_device_file())
    second.nickname.setText("Cedar")
    second.start.click()
    connections = []
    for dialog in (first, second):
        phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
        wait_for(lambda: frames)
        dialog.remember.click()
        dialog.approve()
        dialog.control.click()
        dialog.launch.click()
        dialog.add_project(tmp_path)
        dialog.refresh()
        wait_for(lambda: frames[-1].get("projects"))
        connections.append((phone, frames))
    phone, frames = connections[0]
    other, replies = connections[1]
    first.duration.setCurrentIndex(1)
    original = first.device_file.read_bytes()
    token = next(row["credential"] for row in frames if "credential" in row)
    project = frames[-1]["projects"][0]["id"]
    menu = mobile.phone_menu(owner)
    next(a for a in menu.actions() if a.objectName() == "phoneOverview").trigger()
    overview = owner.findChild(mobile.ShareOverview)
    try:
        assert overview.table.rowCount() == 2 and overview.selected() is first
        assert overview.table.item(0, 5).text() == "1"
        assert ":" in overview.table.item(0, 10).text()
        assert overview.table.item(0, 6).text() == "Meadow"
        assert overview.table.item(0, 7).text() == first.name(first.selected)
        assert overview.table.item(1, 8).text() == "—"
        assert ":" in overview.table.item(0, 4).text()
        overview.toggle.click()
        wait_for(lambda: frames[-1].get("temporaryReadOnly"))
        assert not frames[-1]["control"] and not frames[-1]["images"] and not frames[-1]["projects"]
        assert "Orchard" in frames[-1]["screen"]
        assert first.control.isChecked() and first.launch.isChecked()
        assert first.device_file.read_bytes() == original
        assert replies[-1]["control"] and not second.temporary_read_only
        for action in ({"text": "no"}, {"key": "return"}, {"paste": "blocked"},
                       {"launch": "shell", "project": project}, None):
            frames.clear()
            if action:
                phone.sendTextMessage(json.dumps(dict(action, target=first.selected)))
            else:
                phone.sendBinaryMessage(first.selected.encode() + b"photo")
            wait_for(lambda: any(row.get("accepted") is False for row in frames))
        other.sendTextMessage(json.dumps({"target": second.selected, "text": "ok"}))
        wait_for(lambda: writes)
        assert writes == [b"ok"]
        overview.refresh()
        assert overview.table.item(1, 8).text() == second.last_action != "—"
        assert overview.table.item(0, 8).text() == "—"
        phone.abort()
        wait_for(lambda: first.phone is None)
        resumed, messages = connect(first, {"resume": token})
        wait_for(lambda: any(row.get("temporaryReadOnly") for row in messages))
        mobile.pause_phone_control(True)
        overview.toggle.click()
        assert not first.temporary_read_only and not first.can_control(first.phone, first.selected)
        mobile.pause_phone_control(False)
        wait_for(lambda: messages[-1].get("control"))
        assert messages[-1]["projects"] and first.device_file.read_bytes() == original
        first.reject()
        overview.refresh()
        assert overview.table.rowCount() == 1 and overview.selected() is second
        resumed.abort()
    finally:
        overview.close()
        mobile.pause_phone_control(False)
        mobile.stop_all_shares()


@pytest.mark.parametrize("stop", [False, True])
def test_only_this_share_disables_next_launch(share, stop):
    dialog, term, phone, frames, _ = idle_share(share)
    owner, path = dialog.parent(), dialog.device_file
    dialog.control.setChecked(True)
    dialog.duration.setCurrentIndex(1)
    dialog.autostart.click()
    dialog.temporary_read_only = True
    dialog.publish_state()
    assert mobile.label("可执行命令", "Commands allowed") in dialog.startup_note.text()
    assert dialog.duration.currentText() in dialog.startup_note.text()
    assert dialog.once.isVisible()
    (dialog.disable_and_stop if stop else dialog.once).click()
    assert json.loads(path.read_text())["autostart"] is False
    if not stop:
        assert dialog.server.isListening() and dialog.temporary_read_only
        dialog.reject()
    mobile.start_saved_shares(owner)
    assert not mobile.sharing_windows()


def test_extend_active_share_without_changing_default(share):
    dialog, term, phone, frames, _ = idle_share(share)
    assert all(button.isHidden() for button in dialog.extensions)
    dialog.duration.setCurrentIndex(1)
    original = dialog.expires_at
    mono = dialog.monotonic_end
    for button, seconds in zip(dialog.extensions, (900, 4500)):
        assert button.isVisible()
        button.click()
        assert dialog.expires_at == original + seconds
        assert dialog.monotonic_end == mono + seconds
        wait_for(lambda: frames[-1].get("shareDeadline") == original + seconds)
        assert json.loads(dialog.device_file.read_text())["duration"] == 30
    dialog.monotonic_end = time.monotonic() - 1
    dialog.extensions[0].click()
    assert not mobile.sharing_windows()


def test_stop_and_disable_warns_if_settings_cannot_be_saved(share, monkeypatch):
    dialog, term, phone, frames, _ = idle_share(share)
    owner, path = dialog.parent(), dialog.device_file
    dialog.autostart.click()

    def unavailable(*args):
        raise OSError("Storage unavailable")

    monkeypatch.setattr(mobile, "save_device", unavailable)
    dialog.disable_and_stop.click()
    assert not mobile.sharing_windows()
    assert mobile.requires_review(path)
    warning = owner.statusBar().currentMessage()
    assert mobile.label("权限未保存", "Settings not saved") in warning
    assert mobile.label("正在重试", "Retrying") not in warning
    mobile.start_saved_shares(owner)
    assert not mobile.sharing_windows()


@pytest.mark.parametrize("index, extra", [(0, 900), (1, 3600)])
def test_status_bar_renewal_is_scoped_to_current_deadline(share, index, extra):
    dialog, term, phone, frames, _ = idle_share(share)
    dialog.duration.setCurrentIndex(1)
    dialog.hide_sharing()
    dialog.refresh()
    assert dialog.expiry_prompt is None
    dialog.monotonic_end = time.monotonic() + 299
    dialog.refresh()
    prompt = dialog.expiry_prompt
    assert prompt and prompt.isVisible() and dialog.phone_name() in dialog.expiry_notice.text()
    dialog.refresh()
    assert dialog.expiry_prompt is prompt
    end = dialog.expires_at
    prompt.findChildren(QPushButton)[index].click()
    assert dialog.expiry_prompt is None and not dialog.isVisible()
    assert dialog.expires_at == end + extra
    wait_for(lambda: frames[-1].get("shareDeadline") == end + extra)
    dialog.expires_at = time.time() + 15
    dialog.refresh()
    assert dialog.expiry_prompt is not None
    dialog.duration.setCurrentIndex(0)
    assert dialog.expiry_prompt is None


@pytest.mark.skipif(not os.getenv("STELLAR_PHONE_SOAK"), reason="Five-minute phone sharing soak")
def test_phone_sharing_soak(share):
    first, writes = share
    duration = {"long": 1800, "extended": 7200}.get(os.getenv("STELLAR_PHONE_SOAK"), 300)
    second = mobile.Pairing(first.parent(), first.terminal, mobile.new_device_file())
    second.show()
    second.start.click()
    peers = []
    try:
        for window, name in ((first, "Linen"), (second, "Cotton")):
            window.nickname.setText(name)
            window.duration.setCurrentIndex(3 if duration > 1800 else 2 if duration > 300 else 1)
            phone, frames = connect(window, {"secret": window.secret, "v": 2})
            wait_for(lambda: frames)
            window.remember.setChecked(True)
            window.approve()
            wait_for(lambda: any("credential" in frame for frame in frames))
            token = next(frame["credential"] for frame in frames if "credential" in frame)
            window.hide_sharing()
            peers.append((window, phone, frames, token))
        first.control.setChecked(True)
        first.monotonic_end = time.monotonic() + duration + 10
        second_end = second.expires_at
        started = time.monotonic()
        step = 0
        while time.monotonic() - started < duration:
            if first.expiry_prompt is not None:
                first.expiry_prompt.findChildren(QPushButton)[0].click()
            for i, (window, phone, frames, token) in enumerate(peers):
                if step % 4 == i:
                    phone.abort()
                    wait_for(lambda: window.phone is None)
                    phone, frames = connect(window, {"resume": token, "frameAck": "1"})
                    peers[i] = window, phone, frames, token
                    wait_for(lambda: any("screen" in f for f in frames))
                for frame in frames:
                    if "frameID" in frame:
                        phone.sendTextMessage(json.dumps({"seenFrame": frame["frameID"]}))
                frames.clear()
                phone.sendTextMessage('{"ping":true}')
                wait_for(lambda: any(f.get("pong") for f in frames))
                assert len(window.clients) == 1 and window.approved
                assert window.control.isChecked() == (i == 0)
            assert not writes and second.expires_at == second_end
            if step % 30 == 0:
                print("soak", step, "seconds", int(time.monotonic() - started), flush=True)
            step += 1
            QTest.qWait(2000)
        assert 890 < first.remaining_seconds() < 920 and step > 100
    finally:
        second.reject()


def test_two_phones_cannot_interleave_text_and_return(share, monkeypatch):
    first, writes = share
    second = mobile.Pairing(first.parent(), first.terminal, mobile.new_device_file())
    second.start.click()
    peers = []
    try:
        for window in (first, second):
            client, frames = connect(window, {"secret": window.secret, "v": 2})
            wait_for(lambda: frames)
            window.approve()
            window.control.click()
            peers.append((window, client, frames))

        def send(index, **action):
            window, client, frames = peers[index]
            frames.clear()
            client.sendTextMessage(json.dumps(dict(action, target=window.selected)))
            wait_for(lambda: any("accepted" in m for m in frames))
            return next(m for m in frames if "accepted" in m)

        owner = first.parent()
        owner.phone_btn = QPushButton(owner)
        mobile.update_phone_button(owner.phone_btn)
        assert owner.phone_btn.property("connectedPhones") == 2
        menu = mobile.phone_menu(owner)
        notice = next(action for action in menu.actions() if action.objectName() == "phoneInputNotice")
        assert not notice.isChecked()
        notice.trigger()
        assert mobile.safety_store().value("showInputNotice", type=bool)
        first.nickname.setText("Orchard phone")
        first_reply = send(0, text="orchard")
        assert first_reply["accepted"]
        assert "Orchard phone" in owner.statusBar().currentMessage()
        overview = mobile.ShareOverview(owner)
        overview.refresh()
        assert any("Orchard phone" in overview.table.item(i, 9).text() for i in range(2))
        overview.close()
        conflict = send(1, text="garden")
        assert not conflict["accepted"], writes
        assert conflict["inputBusy"]
        assert not send(1, key="return")["accepted"]
        assert not send(1, paste="line\nline")["accepted"]
        second.refresh()
        wait_for(lambda: any(m.get("inputBusy") for m in peers[1][2]))
        wait_for(lambda: any(m.get("inputOwner") == "Orchard phone" and m.get("takeIn") in (1, 2, 3)
                             for m in peers[1][2]))
        assert not any("returnTicket" in m for m in peers[1][2])
        assert send(0, key="return", afterText=first_reply["inputTicket"])["accepted"]
        assert send(1, text="garden")["accepted"]
        assert send(1, key="return")["accepted"]
        assert not send(0, key="return", afterText=first_reply["inputTicket"])["accepted"]
        assert writes == [b"orchard", b"\r", b"garden", b"\r"]
        pending = send(0, text="cedar")
        second.refresh_if_active()
        wait_for(lambda: any(row.get("inputBusy") for row in peers[1][2]))
        assert not any(row.get("inputAction") == "take" for row in peers[1][2])
        revision = first.input_turn(first.terminal).revision
        assert not send(1, inputAction="take", revision=revision)["accepted"]
        with monkeypatch.context() as clock:
            later = time.monotonic() + 4
            clock.setattr(mobile, "time", SimpleNamespace(monotonic=lambda: later, time=time.time))
            assert second.input_busy(first.terminal)
            assert not send(1, text="birch")["accepted"]
            second.refresh()
            wait_for(lambda: any(m.get("inputAction") == "take" for m in peers[1][2]))
            assert not send(1, inputAction="take", revision="obsolete")["accepted"]
            assert not send(1, inputAction="release", revision=revision)["accepted"]
            assert send(1, inputAction="take", revision=revision)["accepted"]
            assert not send(0, key="return", afterText=pending["inputTicket"])["accepted"]
            assert writes[-1] == b"cedar"
            assert send(1, text="birch")["accepted"]
            assert send(1, key="interrupt")["accepted"]
            assert not send(0, key="return", afterText=pending["inputTicket"])["accepted"]
            assert writes[-3:] == [b"cedar", b"birch", b"\x03"]
        assert send(0, text="herb")["accepted"]
        first.refresh()
        wait_for(lambda: any(row.get("inputAction") == "release" for row in peers[0][2]))
        revision = next(row["inputRevision"] for row in peers[0][2] if row.get("inputAction") == "release")
        assert send(0, text="s")["accepted"]
        assert not send(0, inputAction="release", revision=revision)["accepted"]
        revision = first.input_turn(first.terminal).revision
        assert send(0, inputAction="release", revision=revision)["accepted"]
        assert second.input_busy(first.terminal) and first.input_busy(first.terminal)
        assert not send(0, key="return")["accepted"]
        blocked = send(1, text="auto")
        assert not blocked["accepted"] and "接管" in blocked["reason"]
        assert not send(1, inputAction="take", revision=revision)["accepted"]
        second.refresh_if_active()
        wait_for(lambda: any(m.get("inputState") == "released" for m in peers[1][2]))
        claim = next(m["inputRevision"] for m in peers[1][2] if m.get("inputState") == "released")
        assert send(1, inputAction="take", revision=claim)["accepted"]
        assert not send(0, inputAction="take", revision=claim)["accepted"]
        assert not second.input_busy(first.terminal)
        assert writes[-2:] == [b"herb", b"s"]
        first.stop()
        assert second.held_turns()
        second.stop()
        assert first.input_turn(first.terminal).owner is None
    finally:
        first.reject()
        second.reject()
        wait_for(lambda: all(c.state() == QAbstractSocket.SocketState.UnconnectedState for _, c, _ in peers))


def test_only_user_writes_invalidate_delayed_phone_return(share):
    from terminal_widget import TerminalWidget

    dialog, writes = share
    term = dialog.terminal
    term._backend = SimpleNamespace(write=lambda data: writes.append(data) is None)
    term._paste_thumbnails = []
    term._write_to_backend = TerminalWidget._write_to_backend.__get__(term)
    ticket = dialog.note_input(term)
    TerminalWidget._forward_process_input(term, "\x1b[1;1R")
    assert dialog.input_turn(term).ticket == ticket
    assert term._write_to_backend(b"local")
    assert dialog.input_turn(term).ticket is None
    assert term._write_to_backend(b"\r")
    assert dialog.input_turn(term) is None
    dialog.note_input(term)
    term._backend = object()
    assert dialog.input_turn(term) is None


def test_desktop_releases_disconnected_owner_and_rechecks_turn(share, monkeypatch):
    dialog, writes = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.click()
    dialog.approve()
    dialog.control.click()
    phone.sendTextMessage(json.dumps({"target": dialog.selected, "text": "partial"}))
    wait_for(lambda: writes)
    first = dialog.input_turn(dialog.terminal)
    dialog.refresh_if_active()
    wait_for(lambda: any(m.get("returnTicket") == first.ticket for m in frames))
    dialog.note_input(dialog.terminal, text=False)
    dialog.refresh()
    wait_for(lambda: frames[-1].get("inputState") == "mine" and "returnTicket" not in frames[-1])
    phone.abort()
    wait_for(lambda: dialog.phone is None)
    owner = dialog.parent()
    extra = QWidget(owner)
    extra._backend = object()
    extra._cleaned_up = False
    extra.is_running = lambda: True
    owner._owns_terminal = lambda term: term in (dialog.terminal, extra)
    dialog.targets["extra"] = (owner, extra, extra._backend)
    dialog.note_input(extra)
    overview = mobile.ShareOverview(owner)
    try:
        assert overview.release.isEnabled() and "2" in overview.table.item(0, 9).text()
        buttons = mobile.QMessageBox.StandardButton
        monkeypatch.setattr(mobile.QMessageBox, "question", lambda *_: buttons.No)
        overview.release.click()
        assert dialog.held_turns()

        def changed(*_):
            dialog.note_input(dialog.terminal)
            return buttons.Yes

        monkeypatch.setattr(mobile.QMessageBox, "question", changed)
        overview.release.click()
        assert dialog.held_turns()
        monkeypatch.setattr(mobile.QMessageBox, "question", lambda *_: buttons.Yes)
        assert overview.release_pane.isEnabled()

        def edit_during_selection(menu, *_):
            dialog.note_input(extra)
            return menu.actions()[-1]

        monkeypatch.setattr(mobile.QMenu, "exec", edit_during_selection)
        overview.release_pane.click()
        assert len(dialog.held_turns()) == 2
        monkeypatch.setattr(mobile.QMenu, "exec", lambda menu, *_: menu.actions()[-1])
        overview.release_pane.click()
        assert dialog.input_turn(extra).owner is None
        assert list(dialog.held_turns()) == [dialog.selected]
        assert not overview.release_pane.isEnabled()
        dialog.note_input(extra)
        overview.release.click()
        assert not dialog.held_turns() and not overview.release.isEnabled()
        assert dialog.input_turn(dialog.terminal).owner is None
        assert dialog.input_turn(extra).owner is None
        assert dialog.persistent and writes == [b"partial"]
    finally:
        overview.close()


def test_desktop_edit_requires_fresh_phone_takeover(share):
    from terminal_widget import TerminalWidget

    dialog, writes = share
    term = dialog.terminal
    term._backend = SimpleNamespace(write=lambda data: writes.append(data) is None)
    dialog.targets[dialog.primary] = (dialog.parent(), term, term._backend)
    term._paste_thumbnails = []
    term._write_to_backend = TerminalWidget._write_to_backend.__get__(term)
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    dialog.control.click()

    def send(**fields):
        frames.clear()
        phone.sendTextMessage(json.dumps(dict(fields, target=dialog.selected)))
        wait_for(lambda: any("accepted" in f for f in frames))
        return next(f for f in frames if "accepted" in f)

    assert term._write_to_backend(b"draft")
    dialog.refresh()
    wait_for(lambda: any(f.get("inputOwner") == "电脑" and 1 <= f.get("takeIn", 0) <= 3 for f in frames))
    assert not send(text="append")["accepted"]
    earlier = dialog.input_turn(term)
    earlier.protected_until = 0
    assert term._write_to_backend(b"x")
    assert not send(inputAction="take", revision=earlier.revision)["accepted"]
    turn = dialog.input_turn(term)
    turn.protected_until = 0
    assert send(inputAction="take", revision=turn.revision)["accepted"]
    ticket = send(text="ok")["inputTicket"]
    assert term._write_to_backend(b"local")
    assert not send(key="return", afterText=ticket)["accepted"]
    assert not send(key="return")["accepted"]
    assert writes == [b"draft", b"x", b"ok", b"local"]
    assert term._write_to_backend(b"\x03")
    assert send(text="new")["accepted"]
    phone.abort()


@pytest.mark.parametrize("arrows,alternate,requires_take", [
    (b"\x1b[C\x1b[D", False, False), (b"\x1bOD", False, False),
    (b"\x1b[A", False, True), (b"\x1bOB", False, True),
    (b"\x1bOA", True, False), (b"\x1b[B", True, False),
    (b"\x1b[Dedit", True, True),
])
def test_navigation_guard_preserves_pending_edits(share, arrows, alternate, requires_take):
    from terminal_turn import local_input
    dialog, _ = share
    term = dialog.terminal
    term.screen._in_alt_screen = alternate
    local_input(term, arrows)
    turn = dialog.input_turn(term)
    assert turn.pending == requires_take
    turn.protected_until = 0
    assert dialog.input_busy(term) == requires_take
    dialog.note_input(term)
    local_input(term, arrows)
    turn = dialog.input_turn(term)
    assert turn.pending and turn.ticket is None
    turn.protected_until = 0
    assert dialog.input_busy(term)


def test_pane_list_ownership_and_read_only_privacy(share):
    from terminal_turn import local_input
    dialog, _ = share
    term = dialog.terminal
    dialog.note_input(term)
    assert dialog.pane_info(dialog.selected, include_input=True)["inputState"] == "mine"
    dialog.release_turn(term)
    assert dialog.pane_info(dialog.selected, include_input=True)["inputState"] == "released"
    local_input(term, b"sample")
    info = dialog.pane_info(dialog.selected, include_input=True)
    assert info["inputOwner"] == "电脑"
    assert all(isinstance(value, str) for value in info.values())
    assert not {"inputRevision", "returnTicket", "inputTicket"}.intersection(info)
    assert not {"inputOwner", "inputState"}.intersection(dialog.pane_info(dialog.selected))


def test_slow_reader_coalesces_output_and_prioritizes_access(share, monkeypatch):
    dialog, writes = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2, "frameAck": "1"})
    wait_for(lambda: frames)
    dialog.approve()
    wait_for(lambda: frames[-1].get("frameID"))
    first = frames[-1]["frameID"]
    from unittest.mock import Mock
    render = Mock(wraps=mobile.phone_screen)
    panes = Mock(wraps=dialog.pane_info)
    monkeypatch.setattr(mobile, "phone_screen", render)
    monkeypatch.setattr(dialog, "pane_info", panes)
    for i in range(40):
        dialog.terminal.screen.display = [f"line {i}"]
        dialog.refresh()
    assert dialog.deferred
    render.assert_not_called()
    panes.assert_not_called()
    phone.sendTextMessage(json.dumps({"seenFrame": "stale"}))
    phone.sendTextMessage(json.dumps({"ping": True}))
    wait_for(lambda: frames[-1].get("pong"))
    assert len([f for f in frames if "frameID" in f]) == 1
    phone.sendTextMessage(json.dumps({"seenFrame": first, "economy": True}))
    wait_for(lambda: frames[-1].get("screen") == "line 39")
    second = frames[-1]["frameID"]
    assert dialog.timer.interval() == 1000
    phone.sendTextMessage(json.dumps({"seenFrame": second}))
    wait_for(lambda: dialog.inflight is None)
    dialog.control.click()
    wait_for(lambda: frames[-1].get("control"))
    assert frames[-1]["frameID"] != second
    assert dialog.timer.interval() == 500
    dialog.terminal.screen.display = ["last"]
    dialog.inflight = (frames[-1]["frameID"], time.monotonic() - 1)
    dialog.refresh()
    wait_for(lambda: frames[-1].get("screen") == "last")
    assert not writes
    phone.abort()


def test_idle_poll_recovers_on_output_and_permission_change(share):
    dialog, _ = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    for change in (lambda: setattr(dialog.terminal.screen, "display", ["Maple"]),
                   lambda: dialog.control.toggle()):
        dialog.refresh()
        dialog._unchanged_since = time.monotonic() - 31
        dialog.refresh()
        assert dialog.timer.interval() == 1000
        change()
        dialog.refresh()
        assert dialog.timer.interval() == 500
    wait_for(lambda: frames[-1].get("screen") == "Maple")
    phone.abort()


def test_older_reader_needs_no_frame_ack(share):
    dialog, _ = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    for line in ("first", "next", "last"):
        dialog.terminal.screen.display = [line]
        dialog.refresh()
    wait_for(lambda: frames[-1].get("screen") == "last")
    assert not any("frameID" in f for f in frames)
    assert [f["screen"] for f in frames if "screen" in f][-3:] == ["first", "next", "last"]
    phone.abort()


def test_slow_route_coalesces_even_after_ack_and_recovers(share):
    dialog, writes = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2, "frameAck": "1"})
    wait_for(lambda: frames)
    dialog.approve()
    wait_for(lambda: frames[-1].get("frameID"))
    phone.sendTextMessage(json.dumps({"seenFrame": frames[-1]["frameID"]}))
    wait_for(lambda: dialog.inflight is None)
    dialog.latency_ms = 800
    dialog.terminal.screen.display = ["slow"]
    dialog.refresh()
    assert dialog.deferred and dialog.last["screen"] != "slow"
    dialog.control.click()
    wait_for(lambda: frames[-1].get("control"))
    phone.sendTextMessage(json.dumps({"seenFrame": frames[-1]["frameID"]}))
    wait_for(lambda: dialog.inflight is None)
    dialog.terminal.screen.display = ["fast"]
    dialog.latency_ms = 30
    dialog.refresh()
    wait_for(lambda: frames[-1].get("screen") == "fast")
    assert not writes
    phone.abort()


def test_history_pages_concurrent_output_and_permissions(share):
    import pyte
    from terminal_screen import CompatibleHistoryScreen

    dialog, writes = share
    term = dialog.terminal
    term.screen = CompatibleHistoryScreen(42, 5, history=320)
    stream = pyte.Stream(term.screen)
    stream.feed("".join(f"🌳 Birch {i}\r\n" for i in range(260)))
    term._command_marks = [20, 200]
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: "screen" in frames[-1])
    session = frames[-1]["session"]

    def page(before="", process=session):
        frames.clear()
        phone.sendTextMessage(json.dumps({"history": "page", "target": dialog.selected,
                                          "session": process, "before": before}))
        wait_for(lambda: any("history" in f for f in frames))
        return next(f for f in frames if "history" in f)

    assert "rows" not in page()
    dialog.scrollback.click()
    assert not dialog.control.isChecked()
    assert json.loads(dialog.device_file.read_text())["scrollback"]
    assert "rows" not in page(process="missing")
    current = page()
    assert current["rows"][current["commands"][0]] == "🌳 Birch 200"
    stream.feed("New line\r\n" * 15)
    older = page(current["before"])
    first = page(older["before"])
    assert first["before"] == "" and older["rows"][older["commands"][0]] == "🌳 Birch 20"
    assert first["rows"] + older["rows"] + current["rows"] == [f"🌳 Birch {i}" for i in range(260)] + [""]
    cursor = page()["before"]
    term.screen.clear_scrollback()
    assert page(cursor)["error"] == "changed"
    stream.feed("\x1b[?1049h")
    assert page()["error"] == "alternate"
    dialog.scrollback.click()
    assert "rows" not in page() and not writes
    assert not json.loads(dialog.device_file.read_text())["scrollback"]
    phone.abort()


def test_full_row_colors_survive_trim_without_padding_or_expanding_highlights(share):
    import pyte
    from PyQt6.QtGui import QColor
    from terminal_screen import CompatibleHistoryScreen

    dialog, _ = share
    term = dialog.terminal
    term.screen = CompatibleHistoryScreen(150, 5, history=10)
    term._get_char_color = lambda *args, **kwargs: QColor("#445566")
    pyte.Stream(term.screen).feed(
        "\x1b[44m\x1b[2K\r\n\x1b[2K树🌳\r\n\x1b[2K\r\n"
        "tag\x1b[0m end\x1b[1;2H")
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2, "colors": "1"})
    wait_for(lambda: frames)
    dialog.approve()
    wait_for(lambda: "screen" in frames[-1])
    frame = frames[-1]
    assert frame["screen"] == " \n树🌳\n\ntag end"
    assert frame["cursor"] == 1
    assert [r for r in frame["colors"] if len(r) == 2] == [[i, 0x445566] for i in range(3)]
    assert [7, 3, -1, 0x445566] in frame["colors"]
    # A final blank cursor row survives trimming without any padding glyph.
    pyte.Stream(term.screen).feed("\x1b[5;1H\x1b[44m\x1b[2K")
    wait_for(lambda: frames[-1].get("screen", "").endswith("\n"))
    assert frames[-1]["colors"][-1] == [4, 0x445566]
    assert frames[-1]["cursor"] == len("\n树🌳\n\ntag end\n".encode("utf-16-le")) // 2
    phone.abort()


def test_color_runs_use_utf16_and_skip_wide_cell_continuations(share):
    import pyte
    from PyQt6.QtGui import QColor
    from terminal_screen import CompatibleHistoryScreen

    dialog, _ = share
    term = dialog.terminal
    term.screen = CompatibleHistoryScreen(30, 4, history=10)
    term._get_char_color = lambda *args, **kwargs: QColor("#da5050")
    pyte.Stream(term.screen).feed("树🌳\x1b[31mABC\x1b[0m\r\n\x1b[31m红\x1b[0m")
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2, "colors": "1"})
    wait_for(lambda: frames)
    dialog.approve()
    wait_for(lambda: "screen" in frames[-1])
    assert frames[-1]["screen"] == "树🌳ABC\n红"
    assert frames[-1]["colors"] == [[3, 3, 0xda5050, -1], [7, 1, 0xda5050, -1]]
    phone.abort()


def test_authenticated_overview_never_replaces_active_phone(share):
    dialog, writes = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: frames[-1].get("session"))
    credential = next(row["credential"] for row in frames if "credential" in row)
    dialog.terminal._last_interaction_sig = ("question",)
    original = dialog.phone, dialog.selected, dialog.deadline, dialog.connected_at
    for key in ("not-paired", credential):
        probe, reply = connect(dialog, {"overview": key})
        wait_for(lambda: probe.state() == QAbstractSocket.SocketState.UnconnectedState)
        assert reply == ([] if key != credential else
                         [{"overview": {"total": 1, "waiting": 1, "running": 0, "failed": 0}}])
        assert original == (dialog.phone, dialog.selected, dialog.deadline, dialog.connected_at)
        assert not writes and dialog.approved
    phone.abort()


def test_same_folder_scope_saved_separately_and_no_qr_inheritance(share, tmp_path):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    term._working_dir = str(tmp_path / "north" / "Maple")
    group = [term]
    for direction in ("north", "south"):
        extra = QWidget(owner)
        extra._working_dir = str(tmp_path / direction / "Maple")
        extra._cleaned_up = False
        extra._backend = SimpleNamespace()
        extra.is_running = lambda: True
        extra.get_split_label = lambda: ""
        group.append(extra)
    owner._owns_terminal = lambda item: item in group
    owner.tab_terminals = {0: group}
    owner.tab_widget = SimpleNamespace(tabText=lambda idx: "Maple")
    term.get_split_label = lambda: ""
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.multiple.click()
    assert len(dialog.targets) == 3
    dialog.same_project.click()
    dialog.scrollback.click()
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: frames[-1].get("panes"))
    assert len(frames[-1]["panes"]) == 2
    project = frames[-1]["panes"][0]["projectID"]
    assert all(pane["projectID"] == project for pane in frames[-1]["panes"])
    dialog.reject()
    wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
    saved = mobile.Pairing(owner, term)
    saved.open_saved()
    assert saved.same_project.isChecked() and saved.scrollback.isChecked()
    assert {row[1] for row in saved.targets.values()} == {term, group[1]}
    assert saved.pane_info(saved.primary)["projectID"] == project
    saved.reject()
    fresh = mobile.Pairing(owner, term)
    fresh.listen()
    assert not fresh.same_project.isChecked() and not fresh.scrollback.isChecked()
    assert len(fresh.targets) == 1
    fresh.reject()


def test_command_jump_marks_only_accepted_return(share):
    dialog, writes = share
    marks = []
    dialog.terminal._record_command_mark = lambda: marks.append(len(writes))
    phone, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.approve()

    def send(key, accepted):
        replies.clear()
        phone.sendTextMessage(json.dumps({"target": dialog.selected, "key": key}))
        wait_for(lambda: any(r.get("accepted") is accepted for r in replies))

    send("return", False)
    dialog.control.click()
    send("tab", True)
    assert not marks
    send("return", True)
    assert marks == [2]
    dialog.terminal._write_to_backend = lambda data: False
    send("return", False)
    assert marks == [2]
    phone.abort()


def test_history_cursor_rejects_eviction_reflow_and_other_process():
    import pyte
    from terminal_screen import CompatibleHistoryScreen
    from mobile_output import scrollback_page

    term = SimpleNamespace(screen=CompatibleHistoryScreen(30, 4, history=128))
    stream = pyte.Stream(term.screen)
    stream.feed("line\r\n" * 180)
    page, cursor = scrollback_page(term, "one", None)
    assert len(page["rows"]) == 124 and cursor is not None
    assert scrollback_page(term, "two", cursor)[0]["error"] == "changed"
    stream.feed("new\r\n" * 18)
    assert scrollback_page(term, "one", cursor)[0]["error"] == "changed"
    _, recent = scrollback_page(term, "one", None)
    term.screen.resize(lines=4, columns=40)
    assert scrollback_page(term, "one", recent)[0]["error"] == "changed"


def test_history_permission_stays_visible_while_control_is_paused(share):
    dialog, _ = share
    dialog.scrollback.click()
    dialog.temporary_read_only = True
    assert mobile.label("含回滚历史", "Scrollback") in dialog.permission_text()
    dialog.scrollback.click()
    assert mobile.label("含回滚历史", "Scrollback") not in dialog.permission_text()


@pytest.mark.skipif(not os.getenv("STELLAR_PHONE_SOAK"), reason="Repeated pairing and teardown")
def test_repeated_revoke_releases_connections_and_timers(share):
    import gc
    import weakref

    first, writes = share
    owner, term = first.parent(), first.terminal
    first.stop()
    refs = []
    for step in range(40):
        dialog = mobile.Pairing(owner, term)
        dialog.show()
        dialog.start.click()
        phone, replies = connect(dialog, {"secret": dialog.secret, "v": 2, "frameAck": "1"})
        wait_for(lambda: replies)
        dialog.remember.setChecked(True)
        dialog.approve()
        wait_for(lambda: any("credential" in frame for frame in replies))
        refs.append(weakref.ref(dialog.phone))
        for row in range(50):
            term.screen.display = [f"Sample {step} {row} " + "树" * 120] * 64
            dialog.refresh()
        path = dialog.device_file
        badge = dialog.sharing_badge
        badge.click()
        assert dialog in badge.rows
        dialog.forget()
        assert not badge.rows and not badge.popup.isVisible() and badge.isHidden()
        assert not path.exists() and not writes
        assert not dialog.clients and not dialog.watches and dialog.connection_id is None
        assert not dialog.server.isListening() and not dialog.probe_timer.isActive()
        wait_for(lambda: phone.state() == QAbstractSocket.SocketState.UnconnectedState)
        phone.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert mobile.sip.isdeleted(dialog)
        if step % 10 == 9:
            gc.collect()
            assert all(ref() is None or mobile.sip.isdeleted(ref()) for ref in refs)


def test_pane_path_requires_exact_visible_launch_folder(share, tmp_path):
    dialog, _ = share
    folder = tmp_path / "North" / "Garden"
    folder.mkdir(parents=True)
    dialog.terminal._working_dir = str(folder)
    dialog.control.setChecked(True)
    dialog.launch.setChecked(True)
    key = next(iter(dialog.projects))
    assert dialog.pane_info(dialog.primary, include_input=True)["launchFolder"] == key
    assert "launchFolder" not in dialog.pane_info(dialog.primary)
    dialog.terminal._working_dir = str(tmp_path / "South" / "Garden")
    assert "launchFolder" not in dialog.pane_info(dialog.primary, include_input=True)
    dialog.terminal._working_dir = str(folder)
    dialog.terminal._ssh_recovery = True
    assert "launchFolder" not in dialog.pane_info(dialog.primary, include_input=True)
    dialog.terminal._ssh_recovery = None
    dialog.launch.setChecked(False)
    assert "launchFolder" not in dialog.pane_info(dialog.primary, include_input=True)


def test_private_dual_stack_addresses(monkeypatch):
    lan = "fd12:3456::3"
    overlay = "fd7a:115c:a1e0::42"
    v4 = "100.99.3.2"
    choices = [lan, overlay, "::", "::1", "fe80::1", "2001:db8::1", "ff02::1", "::ffff:10.1.2.3", v4]
    monkeypatch.setattr(mobile.QNetworkInterface, "allAddresses", lambda: [mobile.QHostAddress(x) for x in choices])
    assert list(mobile.addresses()) == [v4, lan, overlay]
    assert mobile.matching_address(v4, [lan, overlay]) == overlay
    assert mobile.matching_address(overlay, [lan]) is None
    assert mobile.matching_address(lan, [overlay, v4]) is None
    assert mobile.matching_address("10.1.2.4", [lan, "10.1.2.5"]) == "10.1.2.5"
    assert mobile.endpoint_label(overlay, 443) == f"[{overlay}]:443"


def test_tailscale_path_reports_only_confirmed_responses():
    from mobile_discovery import ping_route
    relayed = "pong from orchard (100.99.3.2) via DERP(example) in 100ms\n"
    assert ping_route(relayed + "direct connection not established") == "relay"
    assert ping_route(relayed + "pong from orchard via 192.0.2.3:9000 in 3ms") == "direct"
    assert ping_route("pong from orchard via [2001:db8::3]:9000 in 3ms") == "direct"
    assert ping_route("ping timed out") is None
    assert ping_route("pong from orchard via unknown in 3ms") is None


def test_direct_attempt_limited_to_connected_phone(share):
    from unittest.mock import patch
    dialog, _ = share
    assert dialog.tailscale_peer() is None
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.remember.setChecked(True)
    dialog.approve()
    assert dialog.tailscale_peer() is None and dialog.route_button.isHidden()
    peer = "fd7a:115c:a1e0::42"
    with patch.object(dialog.host, "currentText", return_value="fd7a:115c:a1e0::1"), patch.object(
            dialog.phone, "peerAddress", return_value=mobile.QHostAddress(peer)), patch.object(
            mobile, "tailscale_binary", return_value="tailscale"), patch.object(mobile.QProcess, "start") as start:
        dialog.try_direct()
        dialog.try_direct()
        start.assert_called_once_with("tailscale", ["ping", "--c=5", "--timeout=2s", "--until-direct=true", peer])
        assert not dialog.route_button.isEnabled()
        process = dialog.route_process
        client.close()
        wait_for(lambda: dialog.phone is None)
        assert dialog.route_process is None and dialog.route_result.isHidden()
        process.finished.emit(1, mobile.QProcess.ExitStatus.NormalExit)
        assert dialog.route_result.isHidden()

def test_saved_phone_switches_ip_family_without_new_credentials(share, monkeypatch):
    dialog, _ = share
    owner, term = dialog.parent(), dialog.terminal
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in f for f in frames))
    token = next(f["credential"] for f in frames if "credential" in f)
    record = json.loads(dialog.device_file.read_text())
    dialog.reject()
    wait_for(lambda: client.state() == QAbstractSocket.SocketState.UnconnectedState)
    monkeypatch.setattr(mobile, "addresses", lambda: ["127.0.0.1", "::1"])
    for host in ("::1", "127.0.0.1"):
        restored = mobile.Pairing(owner, term)
        restored.host.setCurrentText(host)
        restored.host.textActivated.emit(host)
        restored.open_saved()
        assert restored.server.serverAddress().toString() == host
        assert mobile.endpoint_label(host, record["port"]) in restored.summary()
        saved = json.loads(restored.device_file.read_text())
        assert saved == dict(record, host=host)
        client, frames = connect(restored, {"resume": token})
        wait_for(lambda: any("screen" in f for f in frames))
        restored.reject()
        wait_for(lambda: client.state() == QAbstractSocket.SocketState.UnconnectedState)


def test_relay_management_keeps_pairing_and_isolates_ssh_hosts(share, monkeypatch):
    from concurrent.futures import Future
    from PyQt6.QtCore import QObject
    from PyQt6.QtWidgets import QMessageBox

    dialog, writes = share
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in m for m in replies))
    desktop, phone, relay = "100.75.4.10", "100.75.4.11", "100.75.4.12"
    record = json.loads(dialog.device_file.read_text())
    record["host"] = desktop
    mobile.save_device(dialog.device_file, record)
    host = SimpleNamespace(credential_key=("kite", "a.example"), alias="kite", hostname="a.example")
    other = SimpleNamespace(credential_key=("kite", "b.example"), alias="kite", hostname="b.example")
    session = QObject(dialog)
    session.host_config = host
    session.is_alive = lambda: True
    panel = SimpleNamespace(_session=session, _hosts=[host, other], _extra_hosts=[])
    dialog.parent().remote_panel = panel
    dialog.parent()._ensure_remote_panel = lambda: panel
    page = dialog.relay_page
    dialog.pages.setCurrentWidget(page)
    assert len(page.hosts) == 2
    page.phone.setText(phone)
    page.boot.setChecked(False)
    page.reload()
    assert page.phone.text() == phone and not page.boot.isChecked()
    calls = []

    def submit(func, current, command):
        assert current is session and record["hash"] not in command and record["sealedKey"] not in command and mobile.mobile_keys.unlock(record) not in command
        calls.append(command)
        f = Future()
        f.set_result(dict(installed=len(calls) < 3, enabled=False, state="active" if len(calls) == 1 else "inactive",
                          listen=relay, phone=phone))
        return f

    session.submit = submit
    from PyQt6.QtCore import QTimer

    def decline():
        prompt = QApplication.activeModalWidget()
        if isinstance(prompt, QMessageBox):
            prompt.button(QMessageBox.StandardButton.No).click()

    QTimer.singleShot(30, decline)
    page.run("install")
    assert not page.busy and not calls
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    page.buttons["install"].click()
    page.run("install")
    wait_for(lambda: not page.busy)
    assert len(calls) == 1 and dialog.relay_routes[0]["enabled"], page.result.text()
    assert not dialog.relay_hosts()  # loopback is never advertised as an overlay
    page.apply("check", host, desktop, phone, False,
               dict(installed=True, enabled=False, state="inactive", targetIssue="refused", listen=relay, phone=phone))
    assert mobile.label("电脑拒绝连接", "Desktop refused") in page.result.text()
    assert mobile.label("中继端口未监听", "Relay listener inactive") in page.result.text()
    assert dialog.relay_routes[0]["enabled"]
    page.host.setCurrentIndex(1)
    assert page.boot.isChecked()
    page.host.setCurrentIndex(0)
    assert not page.boot.isChecked()
    page.run("stop")
    wait_for(lambda: not page.busy)
    assert not json.loads(dialog.device_file.read_text())["relayRoutes"][0]["enabled"]
    page.run("uninstall")
    wait_for(lambda: not page.busy)
    updated = json.loads(dialog.device_file.read_text())
    assert updated["relayRoutes"] == [] and updated["hash"] == record["hash"]
    assert len(calls) == 3 and not writes
    client.abort()


def test_live_relay_reload_bound_to_pairing_and_listener(share, monkeypatch):
    dialog, writes = share
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in frame for frame in frames))
    desktop, phone, relay = ("fd7a:115c:a1e0::" + suffix for suffix in ("20", "21", "22"))
    monkeypatch.setattr(dialog.host, "currentText", lambda: desktop)
    monkeypatch.setattr(dialog.phone, "peerAddress", lambda: mobile.QHostAddress(phone))
    route = dict(host=relay, phone=phone, desktop=desktop, alias="orchard", enabled=True)
    record = json.loads(dialog.device_file.read_text())
    record.update(host=desktop, relayRoutes=[route])
    for changes in (dict(hash="a" * 64), dict(port=0), dict(host=phone)):
        mobile.save_device(dialog.device_file, dict(record, **changes))
        dialog.check_address()
        assert not dialog.relay_hosts()
    mobile.save_device(dialog.device_file, record)
    dialog.check_address()
    wait_for(lambda: any(frame.get("relayHosts") == [relay] for frame in frames))
    assert not dialog.route_button.isHidden() and dialog.approved
    monkeypatch.setattr(dialog.phone, "peerAddress", lambda: mobile.QHostAddress(relay))
    dialog.latency_ms = 54
    dialog.update_latency_tip()
    assert dialog.route_button.isHidden()
    assert relay in dialog.route_status.text() and "54 ms" in dialog.route_status.text()
    frames.clear()
    mobile.save_device(dialog.device_file, dict(record, relayRoutes=[]))
    dialog.check_address()
    wait_for(lambda: any(frame.get("relayHosts") == [] for frame in frames))
    assert dialog.approved and not writes
    client.abort()


def test_relay_authorized_reuse_and_deferred_retirement(share, monkeypatch):
    import relay_maintenance as maintenance
    from PyQt6.QtWidgets import QMessageBox

    dialog, writes = share
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in frame for frame in frames))
    path = dialog.device_file
    record = json.loads(path.read_text())
    desktop, phone, relay = ("fd7a:115c:a1e0::" + suffix for suffix in ("40", "41", "42"))
    monkeypatch.setattr(dialog.host, "currentText", lambda: desktop)
    monkeypatch.setattr(dialog.phone, "peerAddress", lambda: mobile.QHostAddress(phone))
    mobile.save_device(path, dict(record, host=desktop))
    old = path.with_name("phone-garden.json")
    entry = dict(ssh="garden", alias="garden", binding="c" * 64, version=2, enabled=True, reuse=True,
                 host="100.75.4.42", phone="100.75.4.41", desktop="100.75.4.40", boot=True)
    mobile.save_device(old, dict(relayRoutes=[entry]))
    jobs = []

    pem = mobile.mobile_keys.unlock(record)

    def dispatch(key, command, done):
        assert key == "garden" and record["sealedKey"] not in command and pem not in command
        jobs.append(done)

    monkeypatch.setattr(maintenance, "dispatch", dispatch)
    maintenance.maintain(dialog, [path, old])
    jobs.pop()(dict(installed=True, listen=relay, enabled=True, state="active", version=2,
                    phone=phone, binding=entry["binding"]))
    assert dialog.relay_hosts() == [relay]
    assert json.loads(path.read_text())["settings"] == record["settings"]
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(maintenance, "start_cleanup", maintenance.drain)
    dialog.forget()
    jobs.pop()(None)
    assert list(path.parent.glob("retire-*.json")) and not path.exists()
    menu = mobile.phone_menu(dialog.parent())
    submenu = menu.findChild(mobile.QMenu, "phoneRelayCleanup")
    assert "garden" in submenu.actions()[0].text()
    assert mobile.label("等待重试", "retry pending") in submenu.actions()[0].text()
    submenu.actions()[-1].trigger()
    submenu.actions()[-1].trigger()
    assert len(jobs) == 1
    jobs.pop()(dict(installed=False))
    assert not list(path.parent.glob("retire-*.json")) and not writes
    assert any("garden" in row and "TCP" in row for row in mobile._share_history)
    mobile.fill_phone_menu(menu, dialog.parent())
    assert not any(a.menu() and a.menu().objectName() == "phoneRelayCleanup" for a in menu.actions())
    client.abort()


def test_review_protects_idle_paired_and_connected_listeners(share, monkeypatch):
    from PyQt6.QtWidgets import QDialog, QMessageBox, QListWidget
    import relay_maintenance as maintenance
    dialog, _ = share
    page = dialog.relay_page
    mobile.save_device(dialog.device_file, dict(port=41010))
    host = SimpleNamespace(credential_key=("orchard", "orchard.example"))
    example = dict(version=2, desktop="100.75.4.10", phone="100.75.4.11")
    rows = [dict(example, port=41010 + n, active=int(n == 1)) for n in range(3)]
    calls = []

    def review(box):
        listing = box.findChild(QListWidget)
        for index in range(3):
            item = listing.item(index)
            assert (item.data(Qt.ItemDataRole.CheckStateRole) is not None) == (index == 2)
        listing.item(2).setCheckState(Qt.CheckState.Checked)
        return 1

    def fake_dispatch(key, cmd, callback):
        calls.append(cmd)
        callback(dict(routes=rows) if len(calls) == 1 else dict(installed=False))

    monkeypatch.setattr(maintenance, "dispatch", fake_dispatch)
    monkeypatch.setattr(QDialog, "exec", review)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    page.review(SimpleNamespace(host_config=host))
    assert len(calls) == 2 and not page.busy


def test_preflight_does_not_steal_session_and_stale_commit_is_rejected(share):
    dialog, writes = share
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: frames[-1].get("session"))
    token = next(row["credential"] for row in frames if "credential" in row)
    before = dialog.phone, dialog.deadline, dialog.connection_id
    assert frames[-1]["handover"]
    prepare = dict(resume=token, prepareFrom=before[-1])
    a, reply = connect(dialog, prepare)
    b, other = connect(dialog, prepare)
    wait_for(lambda: reply and other)
    assert reply == other == [{"prepared": before[-1]}]
    assert before == (dialog.phone, dialog.deadline, dialog.connection_id)
    login = json.dumps(dict(resume=token, handoverFrom=before[-1]))
    a.sendTextMessage(login)
    wait_for(lambda: reply[-1].get("session"))
    after = dialog.phone
    assert after is not before[0] and dialog.connection_id != before[-1]
    b.sendTextMessage(login)
    wait_for(lambda: b.state() == QAbstractSocket.SocketState.UnconnectedState)
    assert dialog.phone is after and dialog.approved and not writes
    a.abort()


def test_phone_click_uses_live_cells_and_respects_pane_settings(share):
    import hashlib
    import pyte
    from terminal_screen import CompatibleHistoryScreen

    dialog, writes = share
    term = dialog.terminal
    term.screen = CompatibleHistoryScreen(42, 6, history=100)
    stream = pyte.Stream(term.screen)
    line = "池🌳 Garden"
    stream.feed("\x1b[?1049h\x1b[?1000h\x1b[?1006h\x1b[3;1H" + line)
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    dialog.control.setChecked(True)
    dialog.scrollback.setChecked(False)
    dialog.refresh()
    wait_for(lambda: any(f.get("mouseScope") == "" for f in frames))
    term._mouse_click_forward_enabled = True
    dialog.refresh()
    wait_for(lambda: any(f.get("mouseScope") for f in frames))
    frame = next(f for f in frames if f.get("mouseScope"))
    request = {k: frame[k] for k in ("target", "session", "mouseScope")}
    request.update(click="tap", row=2, offset=4, rowHash=hashlib.sha256(line.encode()).hexdigest())

    def click(**extra):
        frames.clear()
        phone.sendTextMessage(json.dumps(dict(request, **extra)))
        wait_for(lambda: any(f.get("click") == "tap" for f in frames))
        return next(f["clicked"] for f in frames if f.get("click") == "tap")

    assert click() and click(offset=1)
    assert writes == [b"\x1b[<0;6;3M\x1b[<0;6;3m", b"\x1b[<0;3;3M\x1b[<0;3;3m"]
    writes.clear()
    for invalid in (dict(row=-1), dict(row=6), dict(row=True), dict(offset=2), dict(offset=99),
                    dict(offset=False), dict(target="old"), dict(session="old"), dict(mouseScope="old"),
                    dict(rowHash="stale"), dict(wheel="up")):
        assert not click(**invalid)
    term._mouse_click_forward_enabled = False
    assert not click()
    term._mouse_click_forward_enabled = True
    dialog.control.setChecked(False)
    assert not click()
    dialog.control.setChecked(True)
    stream.feed("\x1b[3;1HNote")
    assert not click()
    stream.feed("\x1b[3;1H" + line + "\x1b[?1000l")
    assert not click()
    stream.feed("\x1b[?1000h")
    assert not click()
    assert not writes
    phone.abort()


def test_phone_wheel_requires_live_mouse_screen_and_control(share, monkeypatch):
    import pyte
    from terminal_screen import CompatibleHistoryScreen
    from terminal_turn import local_input

    dialog, writes = share
    term = dialog.terminal
    term.screen = CompatibleHistoryScreen(42, 6, history=100)
    stream = pyte.Stream(term.screen)
    stream.feed("\x1b[?1049h\x1b[?1000h\x1b[?1006h")
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    dialog.scrollback.setChecked(True)
    dialog.control.setChecked(True)
    wait_for(lambda: any(f.get("wheelEnabled") for f in frames))
    frame = next(f for f in frames if f.get("wheelEnabled"))
    request = {k: frame[k] for k in ("target", "session", "altScreen")}

    def wheel(**extra):
        frames.clear()
        phone.sendTextMessage(json.dumps(dict(request, history="test", **extra)))
        wait_for(lambda: any("scrolled" in f for f in frames))
        return next(f["scrolled"] for f in frames if "scrolled" in f)

    # Emulate two wheel events within a single paint interval.
    deadlines = []
    monkeypatch.setattr(dialog.echo_timer, "start", deadlines.append)
    monkeypatch.setattr(dialog.echo_timer, "isActive", lambda: bool(deadlines))
    assert wheel(wheel="up") and wheel(wheel="down")
    assert len(deadlines) == 1 and 0 < deadlines[0] <= 33
    assert writes == [b"\x1b[<64;22;4M" * 3, b"\x1b[<65;22;4M" * 3]
    writes.clear()
    assert not wheel(wheel="up", session="stale")
    assert not wheel(wheel="up", target="other")
    assert not wheel(wheel="invalid")
    dialog.control.setChecked(False)
    assert not wheel(wheel="up")
    dialog.control.setChecked(True)
    dialog.scrollback.setChecked(False)
    assert not wheel(wheel="up")
    dialog.scrollback.setChecked(True)
    local_input(term, b"pending")
    assert not wheel(wheel="up")
    local_input(term, b"\r")
    term._native_paste_queue = [object()]
    assert not wheel(wheel="up")
    term._native_paste_queue.clear()
    stream.feed("\x1b[?1000l")
    assert not wheel(wheel="up")
    stream.feed("\x1b[?1006l")
    assert not wheel(wheel="up")
    stream.feed("\x1b[?1049l")
    assert not wheel(wheel="up")
    stream.feed("\x1b[?1049h\x1b[?1000h")
    assert not wheel(wheel="up")
    assert not writes
    phone.abort()


def test_background_authorization_and_lease_change(share, tmp_path, monkeypatch):
    import session_host as host
    import sys
    monkeypatch.setenv('STELLAR_SESSION_HOME', str(tmp_path / 'hosts'))
    dialog, writes = share
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.approve()
    dialog.control.setChecked(True)
    dialog.launch.setChecked(True)
    folder = tmp_path.resolve()
    dialog.add_project(folder)
    wait_for(lambda: replies[-1].get("projects"))
    b = host.ManagedBackend(title='Orchard', tray=False)
    sid = b.sid

    def request(token, kind, ok):
        replies.clear()
        client.sendTextMessage(json.dumps(dict(launch=kind, target=dialog.selected, project=token)))
        wait_for(lambda: any(r.get('accepted') is ok for r in replies))

    try:
        assert b.start([sys.executable, '-c', 'input()'], str(folder), 80, 24)
        b.stop(detach=True)
        wait_for(lambda: not host.request(sid, 'status')['attached'])
        row = host.request(sid, 'status')
        request(sid, 'end', False)
        dialog.set_background_grant(row, True)
        dialog.refresh_if_active()
        wait_for(lambda: any(r.get('backgroundSessions') for r in replies))
        entry = next(r['backgroundSessions'][0] for r in replies if r.get('backgroundSessions'))
        token = entry['id']
        assert sid not in str(entry) and row['lease'] not in str(entry)
        assert float(entry['expires']) == row['deadline']
        request(token, 'preview', True)
        assert any(r.get('project') == token and 'preview' in r for r in replies)
        assert host.request(sid, 'status')['lease'] == row['lease']
        assert entry['rights'] == 'preview'
        for kind in ('attach', 'extend', 'end'):
            request(token, kind, False)
        dialog.set_background_grant(row, True, {'extend'})
        request(token, 'preview', False)
        token = next(iter(dialog.background_grants))
        request(token, 'preview', False)
        request(token, 'extend', True)
        assert next(iter(dialog.background_grants.values()))['rights'] == {'extend'}
        request(token, 'extend', False)
        assert host.request(sid, 'status')['deadline'] == row['deadline'] + 7200
        b = host.ManagedBackend(sid=sid, lease=row['lease'])
        assert b.start([], str(folder), 80, 24)
        b.stop(detach=True)
        wait_for(lambda: not host.request(sid, 'status')['attached'])
        request(token, 'end', False)
        dialog.set_background_grant(host.request(sid, 'status'), True)
        token = next(iter(dialog.background_grants))
        dialog.launch.setChecked(False)
        request(token, 'end', False)
        assert not dialog.background_grants and not writes
        dialog.launch.setChecked(True)
        dialog.add_project(folder)
        dialog.set_background_grant(host.request(sid, 'metrics'), True, {'end'})
        request(next(iter(dialog.background_grants)), 'end', True)
        wait_for(lambda: not host.credential(sid).exists())
    finally:
        b.stop()
        if host.credential(sid).exists():
            try:
                host.request(sid, 'end')
            except host.ERRORS:
                pass


def test_phone_attaches_exact_background_process(share, tmp_path, monkeypatch):
    import session_host as host
    from terminal_widget import TerminalWidget
    import sys
    monkeypatch.setenv('STELLAR_SESSION_HOME', str(tmp_path / 'hosts'))
    dialog, _ = share
    owner = dialog.parent()
    child = TerminalWidget(owner)
    dialog.terminal.get_split_label = lambda: None
    owner.tab_terminals = {0: [dialog.terminal], 1: [child]}
    owner.active_terminal = None
    owner.tab_widget = SimpleNamespace(currentWidget=lambda: None, tabText=lambda i: "Garden")
    owner._owns_terminal = lambda item: item in (dialog.terminal, child)
    owner._add_new_tab = lambda **kwargs: 1
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.approve()
    dialog.control.setChecked(True)
    dialog.launch.setChecked(True)
    folder = tmp_path.resolve()
    dialog.add_project(folder)
    b = host.ManagedBackend(title='Orchard', tray=False)
    try:
        assert b.start([sys.executable, '-c', 'print("leaf");input()'], str(folder), 80, 24)
        b.stop(detach=True)
        wait_for(lambda: not host.request(b.sid, 'status')['attached'])
        dialog.set_background_grant(host.request(b.sid, 'metrics'), True, {'attach'})
        token = next(iter(dialog.background_grants))
        client.sendTextMessage(json.dumps(dict(launch='attach', project=token, target=dialog.selected)))
        wait_for(lambda: any(r.get('created') for r in replies))
        assert child._backend._child_pid == b._child_pid
        assert dialog.targets[dialog.selected][1] is child
        assert not dialog.background_grants
        wait_for(lambda: 'leaf' in str(child.screen.display))
    finally:
        child.stop_process()
        child.cleanup()
        if host.credential(b.sid).exists():
            try:
                host.request(b.sid, 'end')
            except host.ERRORS:
                pass


def test_independent_background_preview(share, tmp_path, monkeypatch):
    import session_host as host
    import sys
    monkeypatch.setenv('STELLAR_SESSION_HOME', str(tmp_path / 'hosts'))
    dialog, writes = share
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    dialog.control.setChecked(False)
    assert not dialog.launch.isChecked() and not dialog.projects
    b = host.ManagedBackend(title='Garden', tray=False)
    try:
        assert b.start([sys.executable, '-u', '-c', 'print("pears"); input()'], str(tmp_path.resolve()), 80, 24)
        b.stop(detach=True)
        wait_for(lambda: not host.request(b.sid, 'status')['attached'] and
                 'pears' in str(host.request(b.sid, 'preview')))
        row = host.request(b.sid, 'metrics')
        dialog.set_background_grant(row, True, {'preview', 'attach', 'extend', 'end'})
        dialog.refresh_if_active()
        wait_for(lambda: any(f.get('backgroundSessions') for f in frames))
        frame = next(f for f in frames if f.get('backgroundSessions'))
        assert not frame['control'] and not frame['projects']
        item = frame['backgroundSessions'][0]
        assert item['rights'] == 'preview'
        for index, kind in enumerate(['preview', 'shell', 'codex', 'end', 'extend', 'attach', 'preview']):
            if index == 6:
                dialog.set_background_grant(row, False)
            frames.clear()
            client.sendTextMessage(json.dumps(dict(launch=kind, target=dialog.selected, project=item['id'])))
            wait_for(lambda: any('accepted' in f for f in frames))
            result = next(f for f in frames if 'accepted' in f)
            if index == 0:
                assert result['accepted'] and 'pears' in result['preview']
            else:
                assert not result['accepted'] and 'preview' not in result
        assert not writes and host.request(b.sid, 'status')['lease'] == row['lease']
    finally:
        b.stop()
        if host.credential(b.sid).exists():
            host.request(b.sid, 'end')


def test_pending_phone_stop_expires_on_shell_activity(share, tmp_path, monkeypatch):
    dialog, _ = share
    folder = tmp_path.resolve()
    monkeypatch.setattr(dialog, 'permits_launch', lambda *_: True)
    dialog.projects['garden'] = folder
    row = dict(id='a' * 32, cwd=str(folder), title='Garden', deadline=None,
               lease='spring', jobs=[25], shell_only=True, last_output=10)
    dialog.set_background_grant(row, True, {'end', 'preview'})
    original = next(iter(dialog.background_grants))
    latest = dict(row)
    monkeypatch.setattr(dialog, 'read_background', lambda callback: callback([latest]))
    for activity in (10, 11):
        latest['last_output'] = activity
        dialog.background_check_at = 0
        dialog.refresh_background()
        assert (original in dialog.background_grants) == (activity == 10)
    fresh, = dialog.background_grants.values()
    assert fresh['rights'] == {'end', 'preview'}
    assert fresh['last_output'] == 11


def test_close_during_route_probe(share, monkeypatch):
    import sys
    dialog, _ = share
    monkeypatch.setattr(dialog, "tailscale_peer", lambda: "100.75.4.12")
    monkeypatch.setattr(mobile, "tailscale_binary", lambda: sys.executable)
    start = mobile.QProcess.start
    monkeypatch.setattr(mobile.QProcess, "start", lambda proc, *_: start(
        proc, sys.executable, ["-c", "import time; time.sleep(10)"]))
    dialog.try_direct()
    probe = dialog.route_process
    assert probe.waitForStarted(3000)
    dialog.reject()
    mobile.sip.delete(dialog)
    wait_for(lambda: mobile.sip.isdeleted(probe))


@pytest.mark.parametrize("name,expected", [
    ("codex", "codex"), ("claude", "claude"), ("gemini", "gemini"),
    ("opencode", "opencode"), ("agy", "agy"), ("bash", "shell"), ("zsh", "shell"),
    ("ssh", "ssh"), ("nvim", "editor"), ("vim.basic", "editor"),
    ("node", None), ("codex-tools", None), ("", None),
])
def test_phone_input_program_only_reports_known_foreground_names(monkeypatch, name, expected):
    import task_guard
    term = SimpleNamespace(_backend=SimpleNamespace(_master_fd=7))
    monkeypatch.setattr(os, "tcgetpgrp", lambda fd: 42, raising=False)
    monkeypatch.setattr(task_guard, "process_image", lambda pid: "/tools/" + name)
    assert mobile.phone_input_program(term) == expected
    term._ssh_recovery = object()
    assert mobile.phone_input_program(term) == "ssh"


def test_input_program_tracks_foreground_only_with_control(share, monkeypatch):
    dialog, writes = share
    program = "codex"
    monkeypatch.setattr(mobile, "phone_input_program", lambda term: program)
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    wait_for(lambda: "screen" in frames[-1])
    assert "inputProgram" not in frames[-1]
    dialog.control.click()
    wait_for(lambda: frames[-1].get("inputProgram") == "codex")
    program = "shell"
    dialog.refresh()
    wait_for(lambda: frames[-1].get("inputProgram") == "shell")
    dialog.control.click()
    wait_for(lambda: "inputProgram" not in frames[-1])
    assert not writes
    phone.abort()


def test_promote_preserves_only_existing_phone_target(share, monkeypatch):
    dialog, _ = share
    monkeypatch.setattr(mobile, "sharing_windows", lambda: [dialog])
    owner, term, old = dialog.targets[dialog.primary]
    other = object()
    dialog.targets["other"] = (owner, term, other)
    turn = term._phone_input = mobile.InputTurn(old, object(), True)
    receipts = {}
    term._phone_receipts = old, receipts
    term._backend = object()
    mobile.terminal_promoted(term, old)
    assert dialog.target_valid(dialog.targets[dialog.primary])
    assert dialog.targets["other"][2] is other
    assert term._phone_input is turn and turn.backend is term._backend
    assert term._phone_receipts[0] is term._backend and term._phone_receipts[1] is receipts


@pytest.mark.parametrize("kind,interrupt", [
    ("shell", None), ("codex", None), ("shell", "revoke"), ("shell", "close"), ("shell", "move"),
    ("shell", "retarget"),
])
def test_window_list_and_launch_in_named_window(share, tmp_path, monkeypatch, kind, interrupt):
    dialog, term, phone, frames, writes = idle_share(share)
    owner = dialog.parent()
    other = QMainWindow()
    garden = (tmp_path / "Garden").resolve()
    garden.mkdir()
    owner._window_cwd = str(tmp_path.resolve())
    selected = garden
    if interrupt == "retarget":
        selected = tmp_path / "Gate"
        try:
            selected.symlink_to(garden, target_is_directory=True)
        except OSError:
            other.deleteLater()
            dialog.reject()
            pytest.skip("Directory symlinks unavailable")
    other._window_cwd = str(selected)
    other.tab_terminals = {}
    other.active_terminal = None
    other.tab_widget = SimpleNamespace(currentWidget=lambda: None, tabText=lambda i: "Spring")
    windows = [other, owner]
    panel = SimpleNamespace(_ordered_main_windows=lambda app: windows, _folder_aliases={},
                            _folder_key=lambda w: w._window_cwd)
    owner._iter_navigators = lambda: [panel]
    child = QWidget(other)
    child._cleaned_up = False
    child._backend = None
    child._screen_lock = threading.Lock()
    child.screen = SimpleNamespace(display=["Spring"])
    child.get_split_label = lambda: None
    child.is_running = lambda: child._backend is not None
    child.is_starting = lambda: interrupt is not None
    other._owns_terminal = lambda item: item is child
    launched = []

    def add_tab(**kwargs):
        other.tab_terminals[1] = [child]
        return 1

    def start(command, cwd):
        launched.append((command, cwd))
        child._backend = object()

    other._add_new_tab = add_tab
    child.start_process = start
    monkeypatch.setattr("dialogs.get_terminal_shell", lambda: "sample-shell")
    monkeypatch.setattr("local_ai_cli.executable", lambda _: "sample-cli")
    monkeypatch.setattr("local_ai_cli._search_path", lambda: str(garden))
    try:
        dialog.multiple.setChecked(True)
        dialog.control.setChecked(True)
        dialog.launch.setChecked(True)
        assert not dialog.window_rows(True)
        dialog.window_list.setChecked(True)
        wait_for(lambda: frames[-1].get("windows"))
        first, second = frames[-1]["windows"]
        assert first["name"] == selected.name and first["project"] == ""
        assert second["project"] and first["id"] != second["id"]
        assert all(not row["project"] for row in dialog.window_rows(False))
        assert str(tmp_path) not in json.dumps(dialog.window_rows(False))
        monkeypatch.setattr(mobile.QDialog, "exec", lambda self: mobile.QDialog.DialogCode.Accepted)
        dialog.authorize_open_folders()
        wait_for(lambda: frames[-1]["windows"][0]["project"])
        token = frames[-1]["windows"][0]["project"]
        request = dict(target=dialog.selected, launch=kind, project=token, window=first["id"])

        def denied(**changes):
            frames.clear()
            phone.sendTextMessage(json.dumps(dict(request, **changes)))
            wait_for(lambda: any(frame.get("accepted") is False for frame in frames))
            assert not launched

        denied(project=second["project"])
        denied(window="missing")
        windows.remove(other)
        denied()
        windows.append(other)
        other._window_cwd = owner._window_cwd
        denied()
        other._window_cwd = str(selected)
        dialog.window_list.setChecked(False)
        denied()
        dialog.window_list.setChecked(True)
        frames.clear()
        phone.sendTextMessage(json.dumps(request))
        if interrupt:
            wait_for(lambda: dialog.pending_launch is not None)
            if interrupt == "revoke":
                dialog.window_list.setChecked(False)
                dialog.window_list.setChecked(True)
            elif interrupt == "close":
                windows.remove(other)
            elif interrupt == "retarget":
                selected.unlink()
                selected.symlink_to(tmp_path, target_is_directory=True)
            else:
                other._window_cwd = owner._window_cwd
            child.is_starting = lambda: False
            dialog.check_launch()
            assert not dialog.targets and not dialog.pending_launch
            wait_for(lambda: any(frame.get("accepted") is False for frame in frames))
            assert not any(frame.get("created") for frame in frames)
            return
        wait_for(lambda: any(frame.get("created") for frame in frames))
        expected = ["sample-shell" if kind == "shell" else "sample-cli"]
        if kind == "codex" and os.name == "posix":
            expected = ["/usr/bin/env", "PATH=" + str(garden), *expected]
        assert launched == [(expected, str(garden))]
        assert dialog.targets[dialog.selected][0] is other
        assert dialog.pane_info(dialog.selected)["windowID"] == first["id"]
        assert dialog.terminal is term and not writes
    finally:
        dialog.reject()
        other.deleteLater()


def test_window_folder_alias_and_scope(share, tmp_path):
    dialog, _ = share
    owner = dialog.parent()
    directory = tmp_path / "Meadow"
    directory.mkdir()
    alias = tmp_path / "Path"
    try:
        alias.symlink_to(directory, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    owner._window_cwd = str(alias)
    panel = SimpleNamespace(_ordered_main_windows=lambda app: [owner], _folder_aliases={}, _folder_key=lambda w: "")
    owner._iter_navigators = lambda: [panel]
    dialog.multiple.setChecked(True)
    dialog.window_list.setChecked(True)
    dialog.control.setChecked(True)
    dialog.launch.setChecked(True)
    dialog.add_project(directory)
    assert dialog.window_rows(True)[0]["project"]
    dialog.terminal._working_dir = str(tmp_path)
    dialog.same_project.setChecked(True)
    assert not dialog.window_rows(True)
    dialog.same_project.setChecked(False)
    alias.unlink()
    alias.symlink_to(tmp_path, target_is_directory=True)
    assert dialog.open_windows(recheck=True)[0][1] == tmp_path.resolve()
    assert not dialog.window_rows(True)[0]["project"]


@pytest.mark.parametrize("steps", [
    ["pkill codex"], ["codex; echo 1"], ["codex --no-sandbox"], ["zsh", "echo hi", "codex"],
    ["export http_proxy=http://localhost:8123", "codex"],
    ["export http_proxy=http://localhost:99999", "export https_proxy=http://localhost:99999", "codex"],
    ["export http_proxy=http://localhost:8123", "export https_proxy=http://localhost:9123", "codex"],
    ["export http_proxy=http://localhost:8123;id", "export https_proxy=http://localhost:8123", "codex"],
    ["codex", None], [], ["codex"], ["codex\n--sandbox danger-full-access --ask-for-approval on-request"],
])
def test_codex_profile_excludes_unrecognized_recipes(steps):
    assert mobile.codex_profile({"commands": steps}) is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX proxy environment")
def test_codex_proxy_without_full_access(share):
    dialog, _ = share
    proxy = "http://localhost:8123"
    preset = {"commands": ["export http_proxy=" + proxy, "export https_proxy=" + proxy, "codex"]}
    dialog.parent().presets = [preset, preset]
    dialog.control.setChecked(True)
    dialog.launch.setChecked(True)
    dialog.codex_profiles.setChecked(True)
    assert not dialog.codex_full.isChecked()
    (profile, env, flags), = dialog.codex_options().values()
    assert profile["port"] == "8123" and profile["full"] is False
    assert env == {"http_proxy": proxy, "https_proxy": proxy} and flags == []
    dialog.control.setChecked(False)
    assert not dialog.codex_options()


def test_codex_project_launch_permissions(share, tmp_path, monkeypatch):
    dialog, _, phone, frames, _ = idle_share(share)
    try:
        folder = tmp_path.resolve()
        full = "codex --sandbox danger-full-access --ask-for-approval on-request"
        owner = dialog.parent()
        owner.presets = [{"name": "Private label", "commands": ["zsh", full]}]
        monkeypatch.setattr("local_ai_cli.executable", lambda _: "sample-cli")
        monkeypatch.setattr("local_ai_cli.interactive_command", lambda _: ["sample-cli"])
        dialog.control.setChecked(True)
        dialog.launch.setChecked(True)
        dialog.add_project(folder)
        dialog.refresh_if_active()
        wait_for(lambda: frames[-1].get("projects"))
        project = next(k for k, v in dialog.projects.items() if v == folder)
        assert not frames[-1].get("codexProfiles")
        dialog.codex_profiles.setChecked(True)
        assert not dialog.codex_options()
        dialog.codex_full.setChecked(True)
        wait_for(lambda: frames[-1].get("codexProfiles"))
        profile, = frames[-1]["codexProfiles"]
        assert profile == {"id": profile["id"], "port": "", "full": True}
        request = dict(target=dialog.selected, launch="codex", project=project, codexProfile=profile["id"])
        launches = []
        monkeypatch.setattr(dialog, "open_phone_tab", lambda *args, **kw: launches.append(args[4]))

        def denied(**kwargs):
            frames.clear()
            phone.sendTextMessage(json.dumps(dict(request, **kwargs)))
            wait_for(lambda: any(m.get("accepted") is False for m in frames))
            assert not launches

        denied()
        denied(confirmFull=1)
        denied(confirmFull=True, launch="shell")
        denied(confirmFull=True, codexProfile="unknown")
        denied(confirmFull=True, command="echo")
        dialog.codex_full.setChecked(False)
        denied(confirmFull=True)
        dialog.codex_full.setChecked(True)
        owner.presets[0]["commands"] = ["codex"]
        denied(confirmFull=True)
        owner.presets[0]["commands"] = [full]
        phone.sendTextMessage(json.dumps(dict(request, confirmFull=True)))
        wait_for(lambda: launches)
        assert launches == [["sample-cli", *full.split()[1:]]]
    finally:
        dialog.reject()


@pytest.mark.parametrize("kind,profile", [
    ("shell", False), ("codex", False),
    pytest.param("codex", True, marks=pytest.mark.skipif(os.name != "posix", reason="POSIX proxy environment")),
])
def test_native_window_picker_starts_in_authorized_window(share, tmp_path, monkeypatch, kind, profile):
    """Exercise the actual navigator, consent dialog, loopback protocol and PTY."""
    from pathlib import Path
    from PyQt6.QtCore import QTimer
    from main_window import MainWindow

    share[0].reject()
    monkeypatch.setenv("STELLAR_DATA_DIR", str(tmp_path / "settings"))
    windows = []
    dialog = phone = child = None
    try:
        for name in ("Gallery", "Workshop", "Terrace"):
            path = tmp_path / name
            path.mkdir()
            window = MainWindow()
            windows.append(window)
            window.show()
            window.working_dir_combo.setCurrentText(str(path.resolve()))
            window._apply_working_dir()
        owner, destination, excluded = windows
        QTest.qWait(150)
        combo = owner.preset_combo
        margins = owner._preset_combo_container.layout().contentsMargins()
        assert margins.top() == margins.bottom() == 3
        assert combo.minimumWidth() == 200
        assert combo.height() >= combo.fontMetrics().height()
        dialog = mobile.Pairing(owner, owner.active_terminal)
        dialog.show()
        dialog.start.click()
        phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
        wait_for(lambda: frames)
        dialog.remember.setChecked(False)
        dialog.approve()
        dialog.multiple.click()
        assert not dialog.window_list.isChecked()
        dialog.window_list.click()
        dialog.control.click()
        dialog.launch.click()

        def approve_selection():
            prompt = QApplication.activeModalWidget()
            choices = prompt.findChild(mobile.QListWidget)
            for i in range(choices.count()):
                item = choices.item(i)
                if Path(item.text()).name != "Workshop":
                    item.setCheckState(Qt.CheckState.Unchecked)
            prompt.accept()

        QTimer.singleShot(0, approve_selection)
        dialog.add_windows.click()
        wait_for(lambda: any(row["name"] == "Workshop" and row["project"]
                             for row in frames[-1].get("windows", [])))
        rows = {row["name"]: row for row in frames[-1]["windows"]}
        assert not rows["Terrace"]["project"]
        selected = rows["Workshop"]
        previous = destination.tab_widget.currentWidget()
        if kind == "codex":
            # Simulate a desktop launched without the CLI's installation directory on PATH.
            tools = tmp_path / "Music Tools"
            tools.mkdir()
            monkeypatch.setattr("local_ai_cli._search_path", lambda: str(tools))
            if os.name == "nt":
                # Exercise the npm-style batch launcher with a space in the path.
                (tools / "codex.cmd").write_text("@echo off\necho ready>music-ready\npause >nul\n")
            else:
                binary = tools / "codex"
                binary.write_text("#!/usr/bin/env node\n")
                binary.chmod(0o755)
                monkeypatch.setenv("PATH", "/usr/bin:/bin")
                request = dict(launch=kind, target=dialog.selected, window=selected["id"], project=selected["project"])
                phone.sendTextMessage(json.dumps(request))
                wait_for(lambda: any("Node.js" in f.get("reason", "") for f in frames))
                assert destination.tab_widget.count() == 1
                node = tools / "node"
                node.write_text('#!/bin/sh\nshift\nprintf "%s\\n" "$http_proxy" "$https_proxy" "$@" > music-ready\nexec /bin/cat\n')
                node.chmod(0o755)
            initial_path = os.environ.get("PATH")
        request = dict(launch=kind, target=dialog.selected, window=selected["id"], project=selected["project"])
        if profile:
            proxy = "http://127.0.0.1:8123/"
            full = "codex --sandbox danger-full-access --ask-for-approval on-request"
            dialog.parent().presets = [{"commands": ["zsh", "export http_proxy=" + proxy, "export https_proxy=" + proxy, full]}]
            dialog.codex_profiles.setChecked(True)
            dialog.codex_full.setChecked(True)
            wait_for(lambda: frames[-1].get("codexProfiles"))
            request.update(codexProfile=frames[-1]["codexProfiles"][0]["id"], confirmFull=True)
        phone.sendTextMessage(json.dumps(request))
        wait_for(lambda: any(f.get("created") for f in frames))
        actual, child, _ = dialog.targets[dialog.selected]
        assert actual is destination and child.is_running()
        if kind == "codex":
            wait_for(lambda: (tmp_path / "Workshop" / "music-ready").exists())
            if profile:
                assert (tmp_path / "Workshop" / "music-ready").read_text().splitlines() == [proxy, proxy, *full.split()[1:]]
                assert next(f for f in frames if f.get("created"))["codexProfile"] == request["codexProfile"]
            assert os.environ.get("PATH") == initial_path
            assert child.is_running()
        assert Path(child._working_dir).resolve() == (tmp_path / "Workshop").resolve()
        assert destination.tab_widget.currentWidget() is previous
        assert dialog.pane_info(dialog.selected)["windowID"] == selected["id"]
        assert excluded.tab_widget.count() == 1
    finally:
        if phone is not None:
            phone.close()
        if dialog is not None:
            dialog.reject()
        if child is not None:
            child.stop_process()
        for window in windows:
            window.close()
            window.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_pairing_vault_migration_and_recovery(share, monkeypatch):
    dialog, _ = share
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in m for m in replies))
    path, owner, term = dialog.device_file, dialog.parent(), dialog.terminal
    record = json.loads(path.read_text())
    assert "key" not in record and "PRIVATE KEY" not in path.read_text()
    vault = mobile.mobile_keys._backend()
    assert len(vault.items) == 1
    legacy = dict(record, key=mobile.mobile_keys.unlock(record))
    legacy.pop("sealedKey")
    legacy.pop("keyRef")
    dialog.reject()
    client.abort()
    vault.items.clear()
    mobile.save_device(path, legacy)
    original = path.read_bytes()
    again = mobile.Pairing(owner, term)
    with monkeypatch.context() as patch:
        patch.setattr(vault, "set_password", lambda *args: (_ for _ in ()).throw(OSError()))
        again.open_saved()
        assert not again.server.isListening() and path.read_bytes() == original
    again.open_saved()
    assert again.server.isListening()
    result = json.loads(path.read_text())
    assert mobile.mobile_keys.unlock(result) == legacy["key"]
    assert "key" not in result and result["cert"] == legacy["cert"]
    assert result["hash"] == legacy["hash"] and result["settings"] == legacy["settings"]
    again.reject()
    saved = vault.items.copy()
    vault.items.clear()
    reopened = mobile.Pairing(owner, term)
    reopened.open_saved()
    assert not reopened.server.isListening() and json.loads(path.read_text()) == result
    vault.items.update(saved)
    reopened.open_saved()
    assert reopened.server.isListening()
    reopened.forget()
    assert not vault.items and not path.exists()


def test_vault_failure_allows_only_explicit_temporary_pairing(share, monkeypatch):
    dialog, _ = share
    client, replies = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: replies)
    vault = mobile.mobile_keys._backend()
    monkeypatch.setattr(vault, "set_password", lambda *args: None)
    dialog.remember.setChecked(True)
    dialog.approve()
    assert not dialog.approved and not dialog.remember.isChecked() and not dialog.device_file.exists()
    dialog.approve()
    wait_for(lambda: any("screen" in m for m in replies))
    assert not dialog.persistent and not any("credential" in m for m in replies)
    client.abort()


def test_pairing_vault_atomic_write_failure(share, tmp_path):
    path = tmp_path / "phone-previous.json"
    original = mobile.new_identity("127.0.0.1")
    mobile.save_device(path, original)

    def fail(*args):
        raise OSError()

    with pytest.raises(OSError):
        mobile.mobile_keys.save(path, original, fail)
    assert json.loads(path.read_text()) == original and not mobile.mobile_keys._backend().items


def test_relay_retirement_partial_failure_and_live_pairing(share, monkeypatch):
    import relay_maintenance as maintenance

    dialog, _ = share
    path = dialog.device_file
    record = dict(dialog.identity, port=41235)
    mobile.save_device(path, record)
    routes = [dict(ssh=name, alias=name, desktop="100.75.4.10", phone="100.75.4.11", version=2)
              for name in ("oak", "lime", "pine")]
    routes[-1]["version"] = 1
    original = mobile.save_device

    def save(target, item):
        if item["ssh"] == "oak":
            raise OSError()
        original(target, item)

    monkeypatch.setattr(mobile, "save_device", save)
    manual = maintenance.queue_retirement(path, routes, record)
    assert manual == ["oak · TCP 41235", "pine · TCP 41235"]
    pending, = path.parent.glob("retire-*.json")
    assert "PRIVATE KEY" not in pending.read_text()
    jobs = []
    monkeypatch.setattr(maintenance, "dispatch", lambda key, cmd, done: jobs.append(done))
    maintenance.drain(path.parent)
    assert not jobs and pending.exists()
    assert mobile.label("已保留", "protected") in next(maintenance.cleanup_rows(path.parent))
    path.unlink()
    maintenance.drain(path.parent)
    jobs.pop()(dict(installed=True))
    assert pending.exists()
    maintenance.drain(path.parent)
    jobs.pop()(dict(installed=False))
    assert not pending.exists()


def test_relay_late_install_restarts_cleanup(share, monkeypatch):
    import relay_maintenance as maintenance

    dialog, _ = share
    path = dialog.device_file
    jobs = []
    monkeypatch.setattr(maintenance, "dispatch", lambda key, cmd, done: jobs.append(done))
    monkeypatch.setattr(maintenance, "start_cleanup", maintenance.drain)
    route = dict(ssh="elm", alias="elm", desktop="100.75.4.10", phone="100.75.4.11", version=2)
    maintenance.retire_late_install(path, route, dict(dialog.identity, port=41235))
    assert len(jobs) == 1
    jobs.pop()(None)
    assert "elm" in next(maintenance.cleanup_rows(path.parent))
    maintenance.drain(path.parent)
    jobs.pop()(dict(installed=False))
    assert not list(maintenance.cleanup_rows(path.parent))


def test_revoke_during_relay_install_persists_before_reply(share, monkeypatch):
    import relay_maintenance as maintenance

    dialog, _ = share
    client, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.remember.setChecked(True)
    dialog.approve()
    wait_for(lambda: any("credential" in frame for frame in frames))
    path = dialog.device_file
    record = json.loads(path.read_text())
    route = dict(ssh="bay", alias="bay", desktop="100.75.4.10", phone="100.75.4.11", version=2)
    finish = maintenance.track_install(path, record, route)
    jobs = []
    monkeypatch.setattr(maintenance, "dispatch", lambda key, cmd, done: jobs.append(done))
    monkeypatch.setattr(maintenance, "start_cleanup", maintenance.drain)
    monkeypatch.setattr(mobile.QMessageBox, "question", lambda *a, **kw: mobile.QMessageBox.StandardButton.Yes)
    dialog.forget()
    assert not path.exists() and not jobs
    pending, = path.parent.glob("retire-*.json")
    assert mobile.label("等待安装结束", "Waiting for installation") in next(maintenance.cleanup_rows(path.parent))
    finish()
    assert len(jobs) == 1
    jobs.pop()(dict(installed=False))
    assert not pending.exists()
    client.abort()


def test_relay_cleanup_rotates_ports_on_one_host(share, monkeypatch):
    import relay_maintenance as maintenance

    dialog, _ = share
    path = dialog.device_file
    route = dict(ssh="bay", alias="bay", desktop="100.75.4.10", phone="100.75.4.11", version=2)
    for port in (41001, 41002):
        maintenance.queue_retirement(path, [route], dict(dialog.identity, port=port))
    jobs = []
    monkeypatch.setattr(maintenance, "relay_command", lambda action, addr, port, *args: port)
    monkeypatch.setattr(maintenance, "dispatch", lambda key, cmd, done: jobs.append((cmd, done)))
    maintenance.drain(path.parent)
    assert len(jobs) == 1
    first, finish = jobs.pop()
    finish(None)
    maintenance.drain(path.parent)
    second, finish = jobs.pop()
    assert first != second
    finish(dict(installed=False))
    maintenance.drain(path.parent)
    retry, finish = jobs.pop()
    assert first == retry
    finish(dict(installed=False))
    assert not list(maintenance.cleanup_rows(path.parent))


def test_vault_prompt_does_not_restore_revoked_pairing(share, monkeypatch):
    dialog, _ = share
    path, owner, term = dialog.device_file, dialog.parent(), dialog.terminal
    legacy = dict(dialog.identity, hash="b" * 64, host="127.0.0.1", port=dialog.server.serverPort())
    dialog.reject()
    mobile.save_device(path, legacy)
    vault = mobile.mobile_keys._backend()
    save = vault.set_password

    def revoke_while_saving(*args):
        path.unlink()
        save(*args)

    monkeypatch.setattr(vault, "set_password", revoke_while_saving)
    reopened = mobile.Pairing(owner, term, path)
    reopened.open_saved()
    assert not reopened.server.isListening() and not path.exists() and not vault.items
    reopened.reject()


def test_pairing_vault_items_are_independent(share, tmp_path):
    records = []
    for suffix in ("oak", "ash"):
        path = tmp_path / f"phone-{suffix}.json"
        mobile.mobile_keys.save(path, mobile.new_identity("127.0.0.1"), mobile.save_device)
        records.append(json.loads(path.read_text()))
    first, second = records
    assert first["keyRef"] != second["keyRef"]
    with pytest.raises(mobile.mobile_keys.StorageError):
        mobile.mobile_keys.unlock(dict(first, sealedKey=second["sealedKey"]))
    mobile.mobile_keys.forget(first)
    assert mobile.mobile_keys.unlock(second)
    mobile.mobile_keys.forget(second)
    assert not mobile.mobile_keys._backend().items


def test_unchanged_phone_display_reuses_only_cells(share, monkeypatch):
    import pyte
    from unittest.mock import Mock
    from PyQt6.QtGui import QColor
    from terminal_screen import CompatibleHistoryScreen

    dialog, _ = share
    term = dialog.terminal
    term.screen = CompatibleHistoryScreen(30, 4, history=10)
    term._render_epoch = 0
    term._get_char_color = lambda *args, **kwargs: QColor("#334455")
    stream = pyte.Stream(term.screen)
    stream.feed("\x1b[31mBird\r\nNest")
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2, "colors": "1"})
    wait_for(lambda: frames)
    dialog.approve()
    wait_for(lambda: "screen" in frames[-1])
    render = Mock(wraps=mobile.phone_screen)
    monkeypatch.setattr(mobile, "phone_screen", render)
    dialog.refresh()
    render.assert_not_called()
    # Permission changes deliberately invalidate the whole frame.
    dialog.control.click()
    wait_for(lambda: frames[-1]["control"])
    render.assert_called_once()
    render.reset_mock()

    term._get_char_color = lambda *args, **kwargs: QColor("#556677")
    term._render_epoch += 1
    dialog.refresh()
    wait_for(lambda: frames[-1]["colors"][0][2] == 0x556677)
    term.screen.cursor_back(1)
    dialog.refresh()
    wait_for(lambda: frames[-1]["cursor"] == 8)
    stream.feed("\x1b[S")
    dialog.refresh()
    wait_for(lambda: frames[-1]["screen"].startswith("Nest"))
    term.screen.resize(4, 20)
    dialog.refresh()
    assert render.call_count == 4
    phone.abort()


def test_project_presets_follow_live_permissions_and_session(share, monkeypatch, tmp_path):
    dialog, writes = share
    owner, term, _ = dialog.targets[dialog.primary]
    owner._window_cwd = str(tmp_path / "Garden")
    monkeypatch.setattr(mobile, "preset_shell_directory", lambda backend: term.get_cwd())
    term.get_cwd = lambda: owner._window_cwd
    owner.local_presets = [{"name": "花圃", "commands": ["echo rose", "echo lily"], "confirm_before_run": True},
                           {"name": "bad", "commands": ["echo\x1b"]}]
    owner.presets = [{"name": "Weather", "commands": ["echo sun"]}]
    program = "shell"
    monkeypatch.setattr(mobile, "phone_input_program", lambda term: program)
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    dialog.control.setChecked(True)
    wait_for(lambda: frames[-1].get("control"))
    origin = dict(target=dialog.selected, session=dialog.session_id(dialog.selected))

    def request(**args):
        start = len(frames)
        phone.sendTextMessage(json.dumps({**origin, **args}))
        field = "presetList" if "presetList" in args else "accepted"
        wait_for(lambda: any(field in f for f in frames[start:]))
        return next(f for f in frames[start:] if field in f)

    assert "items" not in request(presetList="a")
    dialog.pages.setCurrentIndex(1)
    wait_for(dialog.share_presets.isVisible)
    assert dialog.share_presets.isEnabled() and not dialog.share_presets.isChecked()
    QTest.keyClick(dialog.share_presets, Qt.Key.Key_Space)
    wait_for(lambda: frames[-1].get("presetAccess"))
    assert "items" not in frames[-1]
    listing = request(presetList="b")
    assert listing["project"] == "Garden" and listing["omitted"] == 1
    assert str(tmp_path) not in str(listing)
    assert [r["scope"] for r in listing["items"]] == ["project", "global"]
    assert "items" not in request(presetList="unchanged", version=listing["version"])
    token = listing["items"][0]["id"]
    dialog.toggle_read_only()
    assert "items" not in request(presetList="paused")
    assert not request(runPreset=token)["accepted"]
    dialog.toggle_read_only()
    assert dialog.share_presets.isChecked()
    assert not request(runPreset=token, session="stale")["accepted"]
    assert not request(runPreset=token, target="stale")["accepted"]
    assert not request(runPreset=token, text="echo extra")["accepted"]
    for program in ("codex", "ssh", "editor", None):
        assert not request(runPreset=token)["accepted"]
    program = "shell"
    dialog.note_input(term)
    assert not request(runPreset=token)["accepted"]
    dialog.note_input(term, released=True)
    term.get_cwd = lambda: str(tmp_path)
    assert not request(runPreset=token)["accepted"]
    term.get_cwd = lambda: owner._window_cwd
    owner._window_cwd = str(tmp_path / "Other" / "Garden")
    assert not request(runPreset=token)["accepted"]
    owner.local_presets[0]["commands"][0] = "echo tree"
    assert not request(runPreset=token)["accepted"]
    token = request(presetList="c")["items"][0]["id"]
    assert not writes
    assert request(runPreset=token)["accepted"]
    assert writes == [b"echo tree\recho lily\r"]
    dialog.control.setChecked(False)
    assert not dialog.share_presets.isChecked()
    assert "items" not in request(presetList="d")
    assert not request(runPreset=token)["accepted"]
    assert len(writes) == 1
    phone.abort()


@pytest.mark.skipif(not (os.sys.platform.startswith("linux") or os.sys.platform == "darwin"),
                    reason="requires native foreground and cwd lookup")
def test_phone_preset_real_shell_in_project(share, tmp_path, monkeypatch):
    from terminal_backend import UnixBackend

    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("BASH_ENV", raising=False)
    dialog, _ = share
    owner, term, _ = dialog.targets[dialog.primary]
    directory = tmp_path.resolve() / "garden"
    directory.mkdir()
    owner._window_cwd = str(directory)
    owner.local_presets = [{"name": "Order", "commands": ["echo spring > seasons", "echo summer >> seasons"]}]
    backend = UnixBackend()
    assert backend.start(["/bin/sh", "-i"], str(directory))
    try:
        term._backend = backend
        term._write_to_backend = backend.write
        dialog.targets[dialog.primary] = (owner, term, backend)
        wait_for(lambda: mobile.phone_input_program(term) == "shell")
        assert mobile.preset_shell_directory(backend) == str(directory)
        phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
        wait_for(lambda: frames)
        dialog.approve()
        dialog.control.setChecked(True)
        dialog.share_presets.setChecked(True)
        wait_for(lambda: frames[-1].get("presetAccess"))
        origin = dict(target=dialog.selected, session=dialog.session_id(dialog.selected))
        phone.sendTextMessage(json.dumps(dict(origin, presetList="spring")))
        wait_for(lambda: any("items" in f for f in frames))
        catalog = next(f for f in frames if "items" in f)
        assert not catalog["blocker"]
        run = dict(origin, runPreset=catalog["items"][0]["id"])
        phone.sendTextMessage(json.dumps(run))
        wait_for(lambda: any(f.get("presetSent") for f in frames))
        path = directory / "seasons"
        wait_for(lambda: path.exists() and path.read_text().splitlines() == ["spring", "summer"])
        assert backend.write(b"cd ..\r")
        wait_for(lambda: mobile.preset_shell_directory(backend) == str(directory.parent))
        phone.sendTextMessage(json.dumps(run))
        wait_for(lambda: any(f.get("accepted") is False for f in frames))
        assert not (directory.parent / "seasons").exists()
        phone.abort()
    finally:
        backend.stop()


def test_phone_preset_preview_without_foreground_support(share, tmp_path):
    dialog, writes = share
    owner, term, _ = dialog.targets[dialog.primary]
    owner._window_cwd = str(tmp_path)
    owner.local_presets = [dict(name="Preview", commands=["echo preview"])]
    # No foreground process handle, as on a ConPTY or a detached session.
    phone, frames = connect(dialog, {"secret": dialog.secret, "v": 2})
    wait_for(lambda: frames)
    dialog.approve()
    dialog.control.setChecked(True)
    dialog.share_presets.setChecked(True)
    wait_for(lambda: frames[-1].get("presetAccess"))
    origin = dict(target=dialog.selected, session=dialog.session_id(dialog.selected))
    phone.sendTextMessage(json.dumps(dict(origin, presetList="preview")))
    wait_for(lambda: any("items" in f for f in frames))
    catalog = next(f for f in frames if "items" in f)
    assert catalog["blocker"] and catalog["items"][0]["text"] == "echo preview"
    phone.sendTextMessage(json.dumps(dict(origin, runPreset=catalog["items"][0]["id"])))
    wait_for(lambda: any(f.get("accepted") is False for f in frames))
    assert not writes
    phone.abort()
