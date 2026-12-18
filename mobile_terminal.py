"""Single-use, foreground-approved mobile access to one running PTY."""
import datetime as dt
import ipaddress
import json
import secrets
import time
import unicodedata

from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QPainter, QPixmap
from PyQt6.QtNetwork import (QHostAddress, QNetworkInterface, QSslCertificate,
                             QSslConfiguration, QSslKey, QSsl, QSslSocket)
from PyQt6.QtWebSockets import QWebSocketServer
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QDialog, QLabel, QMessageBox,
                             QPushButton, QVBoxLayout)

from app_logging import get_logger
from i18n import get_language, t

logger = get_logger(__name__)


def label(zh, en):
    return zh if get_language().startswith("zh") else en


def addresses():
    networks = [ipaddress.ip_network(n) for n in
                ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "100.64.0.0/10")]
    for address in QNetworkInterface.allAddresses():
        ip = ipaddress.ip_address(address.toString().split("%")[0])
        if any(ip in net for net in networks):
            yield str(ip)


def configure_tls(server, host):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host))]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=True,
                data_encipherment=False, key_agreement=False, key_cert_sign=False,
                crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .sign(key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    config = QSslConfiguration.defaultConfiguration()
    # Pairing uses a one-time secret, not client certificates.
    config.setPeerVerifyMode(QSslSocket.PeerVerifyMode.VerifyNone)
    config.setProtocol(QSsl.SslProtocol.TlsV1_2OrLater)
    config.setLocalCertificate(QSslCertificate(cert.public_bytes(pem)))
    config.setPrivateKey(QSslKey(key.private_bytes(
        pem, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()),
        QSsl.KeyAlgorithm.Rsa))
    server.setSslConfiguration(config)
    return cert.fingerprint(hashes.SHA256()).hex()


def qr_image(payload):
    import qrcode
    qr = qrcode.QRCode()
    qr.add_data(payload)
    matrix = qr.get_matrix()
    size = max(3, 340 // len(matrix))
    pix = QPixmap(len(matrix) * size, len(matrix) * size)
    pix.fill(Qt.GlobalColor.white)
    painter = QPainter(pix)
    for y, row in enumerate(matrix):
        for x, black in enumerate(row):
            if black:
                painter.fillRect(x * size, y * size, size, size, Qt.GlobalColor.black)
    painter.end()
    return pix


def input_bytes(message):
    if message == {"key": "return"}:
        return b"\r"
    text = message.get("text")
    if set(message) != {"text"} or not isinstance(text, str) or not 1 <= len(text) <= 1024:
        return None
    if any(unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in text):
        return None
    return text.encode()


class Pairing(QDialog):
    def __init__(self, owner, terminal):
        super().__init__(owner)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(t("menu.mobile_terminal"))
        self.terminal = terminal
        self.backend = terminal._backend
        self.server = QWebSocketServer("Stellar", QWebSocketServer.SslMode.SecureMode, self)
        self.server.setHandshakeTimeout(5000)
        self.server.setMaxPendingConnections(4)
        self.server.newConnection.connect(self.accept_phone)
        self.phone = None
        self.clients = set()
        self.approved = False
        self.secret = ""
        self.last = None
        self.deadline = 0.0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.finished.connect(self.stop)
        owner.destroyed.connect(self.stop)
        layout = QVBoxLayout(self)
        self.host = QComboBox()
        self.host.addItems(list(dict.fromkeys(addresses())))
        self.start = QPushButton(label("生成一次性二维码", "Create one-time QR code"))
        self.start.setAutoDefault(False)
        self.start.clicked.connect(self.listen)
        self.qr = QLabel()
        self.qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status = QLabel(label("选择手机可访问的局域网或 Tailscale 地址。", "Choose a LAN or Tailscale address reachable by your phone."))
        self.allow = QPushButton(label("核对一致，允许查看", "Codes match · Allow viewing"))
        self.allow.setAutoDefault(False)
        self.allow.clicked.connect(self.approve)
        self.allow.hide()
        self.control = QCheckBox(label("允许手机输入和执行命令（包括 SSH）", "Allow typing and executing commands, including over SSH"))
        self.control.setEnabled(False)
        self.control.toggled.connect(self.refresh)
        close = QPushButton(label("关闭并停止共享", "Close and stop sharing"))
        close.clicked.connect(self.reject)
        close.setDefault(True)
        for widget in (self.host, self.start, self.qr, self.status, self.allow, self.control, close):
            layout.addWidget(widget)
        if not self.host.count():
            self.start.setEnabled(False)
            self.status.setText(label("未找到局域网地址，请连接 Wi-Fi 后重试。", "No private address found. Connect to Wi-Fi and retry."))

    def valid(self):
        term = self.terminal
        return (not sip.isdeleted(term) and self.parent()._owns_terminal(term)
                and term._backend is self.backend and term.is_running() and not term._cleaned_up)

    def listen(self):
        if not self.valid():
            self.reject()
            return
        host = self.host.currentText()
        try:
            pin = configure_tls(self.server, host)
            if not QSslSocket.supportsSsl() or not self.server.listen(QHostAddress(host), 0):
                raise RuntimeError()
            self.secret = secrets.token_urlsafe(32)
            payload = json.dumps(dict(v=1, host=host, port=self.server.serverPort(),
                                      pin=pin, secret=self.secret), separators=(",", ":"))
            self.qr.setPixmap(qr_image(payload))
        except Exception:
            logger.exception("Could not start phone pairing")
            self.stop()
            self.status.setText(label("启动失败，请检查依赖、TLS 和网络地址。", "Check dependencies, TLS support and network address."))
            return
        self.host.setEnabled(False)
        self.start.hide()
        self.status.setText(label("请用手机扫码，5 分钟内有效。", "Scan with the phone within 5 minutes."))
        self.deadline = time.monotonic() + 300
        self.timer.start(500)

    def accept_phone(self):
        socket = self.server.nextPendingConnection()
        if socket is None:
            return
        socket.setParent(self)
        if len(self.clients) >= 4 or not self.secret:
            socket.abort()
            socket.deleteLater()
            return
        self.clients.add(socket)
        socket.setMaxAllowedIncomingFrameSize(8192)
        socket.setMaxAllowedIncomingMessageSize(8192)
        socket.disconnected.connect(lambda: self.drop(socket))
        socket.textMessageReceived.connect(lambda raw: self.receive(socket, raw))
        socket.binaryMessageReceived.connect(lambda _: socket.abort())
        timeout = QTimer(socket)
        timeout.setSingleShot(True)
        timeout.timeout.connect(lambda: socket.abort() if socket is not self.phone else None)
        timeout.start(8000)

    def drop(self, socket):
        self.clients.discard(socket)
        socket.deleteLater()
        if self.phone is socket:
            self.reject()

    def receive(self, socket, raw):
        if socket not in self.clients or not self.valid() or time.monotonic() >= self.deadline:
            socket.abort()
            return
        try:
            message = json.loads(raw)
            if not isinstance(message, dict):
                raise ValueError()
        except (ValueError, RecursionError):
            socket.abort()
            return
        if self.phone is None:
            token = message.get("secret")
            if not self.secret or not isinstance(token, str) or not token.isascii() or not secrets.compare_digest(token, self.secret):
                socket.abort()
                return
            self.secret = ""
            self.phone = socket
            self.server.close()
            self.qr.clear()
            code = f"{secrets.randbelow(1000000):06d}"
            self.status.setText(label("请核对手机上的数字 ", "Check the code on your phone ") + code)
            self.allow.show()
            socket.sendTextMessage(json.dumps({"code": code}))
            return
        if socket is not self.phone:
            socket.abort()
            return
        if message == {"ping": True}:
            if self.approved:
                self.deadline = time.monotonic() + 30
            socket.sendTextMessage('{"pong":true}')
            return
        data = input_bytes(message)
        ok = bool(self.approved and self.control.isChecked() and data
                  and self.terminal._write_to_backend(data))
        socket.sendTextMessage(json.dumps({"accepted": ok}))

    def approve(self):
        if self.phone is None or time.monotonic() >= self.deadline:
            self.reject()
            return
        self.approved = True
        self.deadline = time.monotonic() + 30
        self.allow.hide()
        self.control.setEnabled(True)
        self.status.setText(label("正在共享此窗格的实时屏幕。", "Sharing this pane’s live screen."))
        self.refresh()

    def refresh(self):
        if not self.valid() or time.monotonic() >= self.deadline:
            self.reject()
            return
        if not self.approved or self.phone is None or self.phone.bytesToWrite() > 65536:
            return
        term = self.terminal
        if not term._screen_lock.acquire(blocking=False):
            return
        try:
            screen = "\n".join(line.rstrip() for line in term.screen.display).rstrip()
        finally:
            term._screen_lock.release()
        state = screen, self.control.isChecked()
        if state != self.last:
            self.last = state
            self.phone.sendTextMessage(json.dumps({"screen": screen, "control": state[1]}, ensure_ascii=False))

    def stop(self):
        self.timer.stop()
        self.secret = ""
        self.phone = None
        self.approved = False
        self.server.close()
        self.last = None
        for socket in list(self.clients):
            socket.abort()


def show_pairing(owner):
    existing = owner.findChild(Pairing)
    if existing and existing.isVisible():
        existing.raise_()
        existing.activateWindow()
        return
    term = owner._current_active_terminal()
    if term is None or not term.isVisible() or not term.is_running():
        QMessageBox.information(owner, t("menu.mobile_terminal"), label("请先选择运行中的终端。", "Select a running terminal first."))
        return
    Pairing(owner, term).show()
