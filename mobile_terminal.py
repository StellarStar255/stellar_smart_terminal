"""Explicitly enabled, pinned mobile access to shared terminals."""
import datetime as dt
import hashlib
import ipaddress
import os
from pathlib import Path
import tempfile
import json
import secrets
import sys
import time
import unicodedata

from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer, QSysInfo
from PyQt6.QtGui import QPainter, QPixmap
from PyQt6.QtNetwork import (QHostAddress, QNetworkInterface, QSslCertificate,
                             QSslConfiguration, QSslKey, QSsl, QSslSocket)
from PyQt6.QtWebSockets import QWebSocketServer
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QLabel, QLineEdit, QMenu,
                             QPushButton, QVBoxLayout)

from app_logging import get_logger
from mobile_discovery import Advertisement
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


def pairing_file():
    from utils import get_data_dir, is_frozen
    if is_frozen() or os.environ.get("STELLAR_DATA_DIR"):
        root = get_data_dir()
    else:
        from PyQt6.QtCore import QStandardPaths
        root = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)) / "TerminalSource"
    return root / "mobile_private" / "phone.json"


def paired_files():
    legacy = pairing_file()
    return ([legacy] if legacy.is_file() else []) + sorted(legacy.parent.glob("phone-*.json"))


def preferred_device_file(*, quick_start=False):
    files = paired_files()
    try:
        name = json.loads(pairing_file().with_name("last-device.json").read_text())["file"]
        for path in files:
            if path.name == name:
                return path
    except FileNotFoundError:
        if len(files) == 1:
            return files[0]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    # A fallback for displaying the list is not consent to share with another phone.
    return None if quick_start else next(iter(files), pairing_file())


def network_kind(host):
    ip = ipaddress.IPv4Address(host)
    if ip.is_loopback:
        return "loopback"
    return "tailscale" if ip in ipaddress.ip_network("100.64.0.0/10") else "lan"


def matching_address(original, available, preferred=None):
    if original in available:
        return original
    choices = list(dict.fromkeys(ip for ip in available if network_kind(ip) == network_kind(original)))
    if preferred in choices:
        return preferred
    return choices[0] if len(choices) == 1 else None


def new_device_file():
    return pairing_file().with_name(f"phone-{secrets.token_hex(12)}.json")


def saved_phone_label(path):
    try:
        record = json.loads(path.read_text())
        name = record.get("name") or label("手机", "Phone")
        return f"{name} · {record['host']}:{record['port']}"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return label("无法读取配对 ", "Unreadable pairing ") + path.stem[-6:]


def save_device(path, record):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        try:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        except Exception:
            stream.close()
            Path(stream.name).unlink(missing_ok=True)
            raise
    try:
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def configure_tls(server, host, identity=None):
    if identity is None:
        identity = new_identity(host)
    config = QSslConfiguration.defaultConfiguration()
    config.setPeerVerifyMode(QSslSocket.PeerVerifyMode.VerifyNone)
    config.setProtocol(QSsl.SslProtocol.TlsV1_2OrLater)
    cert = QSslCertificate(identity["cert"].encode())
    key = QSslKey(identity["key"].encode(), QSsl.KeyAlgorithm.Rsa)
    if cert.isNull() or key.isNull() or not cert.expiryDate().isValid():
        raise ValueError("Invalid pairing identity")
    config.setLocalCertificate(cert)
    config.setPrivateKey(key)
    server.setSslConfiguration(config)
    return hashlib.sha256(bytes(cert.toDer())).hexdigest()


def new_identity(host):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host))]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=True,
                data_encipherment=False, key_agreement=False, key_cert_sign=False,
                crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .sign(key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    return {"cert": cert.public_bytes(pem).decode(),
            "key": key.private_bytes(pem, serialization.PrivateFormat.TraditionalOpenSSL,
                                     serialization.NoEncryption()).decode()}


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


_KEYS = {"return": b"\r", "escape": b"\x1b", "tab": b"\t", "interrupt": b"\x03",
         "backspace": b"\x7f", "backtab": b"\x1b[Z"}
_ARROWS = {"up": b"A", "down": b"B", "right": b"C", "left": b"D"}


def input_bytes(message, application_cursor=False):
    if set(message) == {"key"}:
        key = message["key"]
        if not isinstance(key, str):
            return None
        if key in _ARROWS:
            return (b"\x1bO" if application_cursor else b"\x1b[") + _ARROWS[key]
        return _KEYS.get(key)
    text = message.get("text")
    if set(message) != {"text"} or not isinstance(text, str) or not 1 <= len(text) <= 1024:
        return None
    if any(unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in text):
        return None
    return text.encode()


MAX_IMAGE = 4 * 1024 * 1024
TARGET_BYTES = 24


def save_phone_image(jpeg, candidates):
    """Decode on the clipboard worker. Reject oversized images before allocating pixels."""
    from PyQt6.QtCore import QBuffer, QIODevice
    from PyQt6.QtGui import QImageReader
    from terminal_input import _ImageSaveRequest, _save_paste_image

    if not jpeg.startswith(b"\xff\xd8") or len(jpeg) > MAX_IMAGE:
        return None
    source = QBuffer()
    source.setData(jpeg)
    if not source.open(QIODevice.OpenModeFlag.ReadOnly):
        return None
    reader = QImageReader(source, b"jpeg")
    reader.setAutoDetectImageFormat(False)
    size = reader.size()
    if not (0 < size.width() <= 2048 and 0 < size.height() <= 2048):
        return None
    image = reader.read()
    if image.isNull():
        return None
    return _save_paste_image(_ImageSaveRequest(None, image, candidates, None, 0))


def discard_image(future):
    from terminal_input import _remove_paste_file
    if not future.cancelled() and future.exception() is None:
        _remove_paste_file(future.result())


def phone_paste(term, text):
    if not isinstance(text, str) or not text or len(text) > 32768:
        return False
    value = text.replace("\r\n", "\n").replace("\r", "\n")
    if any(c != "\n" and unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in value):
        return False
    if not value.strip("\n") or len(value.encode()) > 32768:
        return False
    return term._write_paste(term._prepare_paste_text(value), require_bracketed=True)


def phone_screen(screen, include_cursor):
    """Map terminal cells to a TextKit UTF-16 position within the same snapshot."""
    rows = [line.rstrip() for line in screen.display]
    cursor = getattr(screen, "cursor", None) if include_cursor else None
    if cursor is None or cursor.hidden or not 0 <= cursor.y < len(rows):
        return "\n".join(rows).rstrip(), None
    row = cursor.y
    cells = screen.buffer[row]
    prefix = "".join(cells[i].data for i in range(min(cursor.x, screen.columns)))
    # Keep blank lines and indentation only as far as the insertion point.
    if len(prefix) > len(rows[row]):
        rows[row] = prefix
    before = "\n".join(rows[:row] + [prefix])
    content = "\n".join(rows).rstrip()
    return (content if len(content) >= len(before) else before), len(before.encode("utf-16-le")) // 2


class Pairing(QDialog):
    def __init__(self, owner, terminal, device_file=None):
        super().__init__(owner)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(t("menu.mobile_terminal"))
        self.terminal = terminal
        self.await_first_pane = terminal is None and not getattr(owner, "tab_terminals", {})
        self.events = []
        self.watches = {}
        self.primary = secrets.token_hex(12)
        self.selected = self.primary
        self.targets = {}
        if terminal is not None and terminal.is_running():
            self.targets[self.primary] = (owner, terminal, terminal._backend)
        self.multiple = QCheckBox(label("同时共享当前已运行的所有窗口和窗格（含 SSH）",
                                        "Include all currently running windows and panes (including SSH)"))
        self.multiple.toggled.connect(self.change_scope)
        self.projects = {}
        self.launch = QCheckBox(label("允许从手机新建终端或启动 Codex", "Allow new terminals and Codex from phone"))
        self.launch.setEnabled(False)
        self.launch.toggled.connect(self.launch_changed)
        self.project_picker = QPushButton(label("添加可启动的项目目录…", "Add project folder…"))
        self.project_picker.setAutoDefault(False)
        self.project_picker.clicked.connect(self.choose_project)
        self.project_picker.hide()
        self.project_names = QLabel()
        self.project_names.setTextFormat(Qt.TextFormat.PlainText)
        self.project_names.setWordWrap(True)
        self.project_names.setMaximumWidth(460)
        self.project_names.hide()
        self.pending_launch = None
        self.launch_timer = QTimer(self)
        self.launch_timer.timeout.connect(self.check_launch)
        self.target_label = QLabel()
        self.target_label.setTextFormat(Qt.TextFormat.PlainText)
        self.target_label.setWordWrap(True)
        self.target_label.setMaximumWidth(480)
        self.update_label()
        self.server = QWebSocketServer("Stellar", QWebSocketServer.SslMode.SecureMode, self)
        self.advertisement = None
        self.computer_name = QSysInfo.machineHostName()[:80]
        self.network_timer = QTimer(self)
        self.network_timer.timeout.connect(self.check_address)
        self.server.setHandshakeTimeout(5000)
        self.server.setMaxPendingConnections(4)
        self.server.newConnection.connect(self.accept_phone)
        self.phone = None
        self.clients = set()
        self.approved = False
        self.secret = ""
        self.device_file = device_file or preferred_device_file()
        self.devices = QPushButton()
        self.devices.setAutoDefault(False)
        self.device_menu = QMenu(self.devices)
        self.devices.setMenu(self.device_menu)
        self.device_menu.aboutToShow.connect(self.populate_devices)
        self.nickname = QLineEdit()
        self.nickname.setMaxLength(40)
        self.nickname.setPlaceholderText(label("手机备注（可选）", "Phone name (optional)"))
        self.nickname.editingFinished.connect(self.save_settings)
        self.update_device_label()
        self.persistent = False
        self.settings_hash = None
        self.device_hash = ""
        self.modern = False
        self.identity = None
        self.last = None
        self.deadline = 0.0
        self.image_job = None
        self.image_timer = QTimer(self)
        self.image_timer.timeout.connect(self.finish_image)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.echo_timer = QTimer(self)
        self.echo_timer.setSingleShot(True)
        self.echo_timer.timeout.connect(self.refresh_if_connected)
        self.finished.connect(self.stop)
        owner.destroyed.connect(self.stop)
        layout = QVBoxLayout(self)
        self.host = QComboBox()
        self.host.addItems(list(dict.fromkeys(addresses())))
        self.start = QPushButton(label("生成一次性二维码", "Create one-time QR code"))
        self.start.setAutoDefault(False)
        self.start.clicked.connect(self.listen)
        self.remember = QCheckBox(label("记住此手机，允许在共享期间自动重连", "Remember this phone and allow reconnection while sharing"))
        self.resume = QPushButton(label("按当前设置向已配对手机共享", "Share with paired phone using these settings"))
        self.resume.setAutoDefault(False)
        self.resume.clicked.connect(self.open_saved)
        self.revoke = QPushButton(label("撤销已配对手机并停止共享", "Revoke paired phone and stop sharing"))
        self.revoke.setAutoDefault(False)
        self.revoke.clicked.connect(self.forget)
        self.resume.setVisible(self.device_file.exists())
        self.revoke.setVisible(self.device_file.exists())
        self.remember.setVisible(not self.device_file.exists())
        self.qr = QLabel()
        self.qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status = QLabel(label("选择手机可访问的局域网或 Tailscale 地址。", "Choose a LAN or Tailscale address reachable by your phone."))
        self.allow = QPushButton(label("核对一致，允许查看", "Codes match · Allow viewing"))
        self.allow.setAutoDefault(False)
        self.allow.clicked.connect(self.approve)
        self.allow.hide()
        self.control = QCheckBox(label("允许手机在所有共享窗格输入和执行命令（含 SSH）", "Allow commands in all shared panes, including SSH"))
        self.control.setEnabled(False)
        self.control.toggled.connect(self.refresh_if_active)
        self.control.toggled.connect(self.cancel_image)
        self.control.toggled.connect(self.input_permission)
        self.settings_warning = QLabel()
        self.settings_warning.setWordWrap(True)
        self.settings_warning.hide()
        self.restore_settings()
        # The QR preference is a hint when the original interface goes away.
        # An explicit choice in this window can also move an existing share.
        self.selected_host = None
        self.preferred_host = None
        self.address_file = pairing_file().with_name("preferred-address.json")
        try:
            preferred = json.loads(self.address_file.read_text())["host"]
            if isinstance(preferred, str) and self.host.findText(preferred) >= 0:
                self.preferred_host = preferred
                self.host.setCurrentText(preferred)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self.host.textActivated.connect(self.remember_address)
        for option in (self.multiple, self.control, self.launch):
            option.toggled.connect(self.save_settings)
        self.sharing_badge = None
        self.hide_button = QPushButton(label("隐藏并保持共享", "Hide and keep sharing"))
        self.hide_button.setAutoDefault(False)
        self.hide_button.clicked.connect(self.hide_sharing)
        self.hide_button.hide()
        self.close_button = QPushButton(label("关闭并停止共享", "Close and stop sharing"))
        self.close_button.clicked.connect(self.reject)
        self.close_button.setAutoDefault(False)
        for widget in (self.devices, self.nickname, self.target_label, self.multiple, self.resume, self.host, self.start, self.qr, self.status, self.remember, self.allow, self.control, self.launch, self.project_names, self.project_picker, self.settings_warning, self.revoke, self.hide_button, self.close_button):
            layout.addWidget(widget)
        if not self.host.count():
            self.start.setEnabled(False)
            self.status.setText(label("未找到局域网地址，请连接 Wi-Fi 后重试。", "No private address found. Connect to Wi-Fi and retry."))

    def remember_address(self, host):
        self.selected_host = self.preferred_host = host
        try:
            save_device(self.address_file, {"host": host})
        except OSError:
            self.status.setText(label("未能保存地址，本次仍可使用。", "Could not save the address. You can still use it now."))

    def update_device_label(self):
        if self.device_file.exists():
            title = saved_phone_label(self.device_file)
        elif self.approved:
            title = label("临时共享", "Temporary share")
        else:
            title = label("配对新手机", "Pair new phone")
        self.devices.setText(title.replace("&", "&&") + label(" · 管理手机", " · Manage phones"))

    def populate_devices(self):
        self.device_menu.clear()
        windows = {w.device_file: w for w in QApplication.topLevelWidgets()
                   if isinstance(w, Pairing) and (w.isVisible() or w.persistent or w.approved)}
        for path in dict.fromkeys([*paired_files(), *windows]):
            window = windows.get(path)
            if path.exists():
                title = saved_phone_label(path)
            elif window is None:
                continue
            else:
                title = window.nickname.text().strip() or label("临时连接", "Temporary connection")
                title += " · " + window.primary[:4]
            if window and (window.approved or window.persistent):
                title += label("（共享中）", " (sharing)")
            action = self.device_menu.addAction(title.replace("&", "&&"))
            action.setEnabled(window is not self)
            action.triggered.connect(lambda _, chosen=path: self.open_phone(chosen))
        self.device_menu.addSeparator()
        self.device_menu.addAction(label("配对另一部手机…", "Pair another phone…"),
                                   lambda: self.open_phone(new_device_file()))

    def open_phone(self, path):
        for window in QApplication.topLevelWidgets():
            if (isinstance(window, Pairing) and window.device_file == path
                    and (window.isVisible() or window.approved or window.persistent)):
                window.restore_window()
                return
        if self.valid():
            Pairing(self.parent(), self.terminal, path).show()

    def closeEvent(self, event):
        if (self.approved or self.persistent) and not getattr(self.parent(), "_batch_closing", False):
            event.ignore()
            self.hide_sharing()
            return
        super().closeEvent(event)

    def settings(self):
        return {"multiple": self.multiple.isChecked(), "control": self.control.isChecked(),
                "launch": self.control.isChecked() and self.launch.isChecked()}

    def restore_settings(self):
        try:
            record = json.loads(self.device_file.read_text())
            digest = record["hash"]
            if not isinstance(digest, str) or len(digest) != 64 or not digest.isascii():
                return
        except (OSError, ValueError, KeyError, TypeError):
            return
        self.settings_hash = digest
        if isinstance(record.get("host"), str):
            self.host.setCurrentText(record["host"])
        if isinstance(record.get("name"), str):
            self.nickname.setText(record["name"])
        saved = record.get("settings")
        if not isinstance(saved, dict):
            saved = {}
        self.multiple.setChecked(saved.get("multiple") is True)
        self.control.setEnabled(True)
        self.control.setChecked(saved.get("control") is True)
        self.launch.setChecked(self.control.isChecked() and saved.get("launch") is True)

    def save_settings(self):
        if not self.settings_hash:
            return
        try:
            record = json.loads(self.device_file.read_text())
            if record["hash"] != self.settings_hash:
                raise ValueError("Pairing changed")
            options = self.settings()
            name = self.nickname.text().strip()
            if record.get("settings") != options or record.get("name", "") != name:
                record["name"] = name
                record["settings"] = options
                save_device(self.device_file, record)
                self.update_device_label()
        except (OSError, ValueError, KeyError, TypeError):
            self.settings_warning.setText(label(
                "设置未保存。下次共享前请核对权限。", "Settings not saved. Check permissions before sharing again."))
            self.settings_warning.show()
        else:
            self.settings_warning.hide()

    @staticmethod
    def target_valid(target):
        owner, term, backend = target
        return (not sip.isdeleted(owner) and not sip.isdeleted(term)
                and owner._owns_terminal(term) and term._backend is backend
                and term.is_running() and not term._cleaned_up)

    def valid(self):
        if self.primary in self.targets:
            return self.target_valid(self.targets[self.primary])
        # Before the first process starts, bind only to the chosen empty pane.
        # Never follow focus into a different tab or a replacement backend.
        term = self.terminal
        return term is None or (not sip.isdeleted(term) and not term._cleaned_up
                                and self.parent()._owns_terminal(term))

    def attach_started_terminal(self):
        if self.primary in self.targets or self.pending_launch:
            return
        if self.terminal is None and self.await_first_pane:
            panes = [term for group in getattr(self.parent(), "tab_terminals", {}).values() for term in group]
            if not panes:
                return
            # Only the first unambiguous desktop pane can be auto-attached.
            # Never adopt a later survivor, or bypass finish_launch when a
            # phone-created process finishes after cancellation.
            self.await_first_pane = False
            if (len(panes) == 1 and self.parent()._owns_terminal(panes[0])
                    and not getattr(panes[0], "_phone_created", False)):
                self.terminal = panes[0]
        term = self.terminal
        if term is None or not term.is_running():
            return
        previous = self.primary
        self.primary = secrets.token_hex(12)
        self.targets[self.primary] = (self.parent(), term, term._backend)
        if self.selected == previous:
            self.selected = self.primary
        if self.approved or self.persistent:
            self.sync_watches()
        self.update_label()

    def name(self, key):
        owner, term, _ = self.targets[key]
        for idx, panes in getattr(owner, "tab_terminals", {}).items():
            if term in panes:
                title = owner.windowTitle()
                tab = owner.tab_widget.tabText(idx)
                pane = term.get_split_label() or str(panes.index(term) + 1)
                return f"{title[:60]} · {tab[:48]} · {pane[:32]}"
        return label("当前终端", "Current terminal")

    def update_label(self):
        if self.selected in self.targets:
            text = label("共享目标  ", "Phone target  ") + self.name(self.selected)
        else:
            text = label("可先连接手机，再在此窗格启动终端，或从手机新建终端。",
                         "Connect now. Start this pane later or create a terminal from your phone.")
        if self.target_label.text() != text:
            self.target_label.setText(text)

    def sync_watches(self):
        for key in set(self.watches) - set(self.targets):
            self.unwatch(key)
        for key, (_, term, _) in self.targets.items():
            if key in self.watches:
                continue
            self.watches[key] = []
            for signal, kind in (("interaction_requested", "waiting"),
                                 ("attention_requested", "idle"), ("alert_matched", "alert")):
                source = getattr(term, signal, None)
                if source is not None:
                    def capture(*_, target=key, category=kind):
                        self.record_event(target, category)
                    self.watches[key].append(source.connect(capture))

    def unwatch(self, key):
        for connection in self.watches.pop(key, []):
            self.disconnect(connection)
        self.events = [event for event in self.events if event["target"] != key]

    def record_event(self, key, kind):
        if key not in self.targets or not self.target_valid(self.targets[key]):
            return
        if not (self.approved or self.persistent):
            return
        self.events.append({"id": secrets.token_hex(12), "target": key, "kind": kind,
                            "time": str(int(time.time()))})
        self.events = self.events[-32:]

    def input_permission(self, enabled):
        self.launch.setEnabled(enabled)
        if not enabled:
            self.launch.setChecked(False)

    def launch_changed(self, enabled):
        self.projects.clear()
        self.project_picker.setVisible(enabled)
        self.project_names.setVisible(enabled)
        self.project_names.clear()
        if enabled and self.valid() and not getattr(self.terminal, "_ssh_recovery", None):
            cwd = (self.terminal.get_cwd() or getattr(self.terminal, "_working_dir", None)
                   if self.terminal is not None else None)
            if not cwd and self.primary not in self.targets:
                cwd = getattr(self.parent(), "_window_cwd", None)
            if cwd:
                self.add_project(cwd)
        if not enabled and self.pending_launch:
            self.finish_launch(False)
        self.refresh_if_active()

    def choose_project(self):
        folder = QFileDialog.getExistingDirectory(self, label("选择手机可启动的目录", "Choose project folder"))
        if not sip.isdeleted(self) and folder and self.launch.isChecked():
            self.add_project(folder)
            self.refresh_if_active()

    def add_project(self, folder):
        try:
            path = Path(folder).resolve(strict=True)
            if not path.is_dir() or path in self.projects.values():
                return
        except (OSError, RuntimeError):
            return
        self.projects[secrets.token_hex(12)] = path
        self.project_names.setText("\n".join(str(item) for item in self.projects.values()))

    def start_tab(self, socket, message):
        from dialogs import get_terminal_shell
        from local_ai_cli import executable
        key, kind, project = (message.get(k) for k in ("target", "launch", "project"))
        if (not self.modern or not self.permits_launch(socket, key)
                or not isinstance(project, str) or project not in self.projects
                or set(message) != {"launch", "target", "project"} or kind not in ("shell", "codex")
                or self.pending_launch or self.image_job):
            socket.sendTextMessage('{"accepted":false}')
            return
        folder = self.projects[project]
        try:
            if folder.resolve(strict=True) != folder or not folder.is_dir():
                raise OSError()
        except (OSError, RuntimeError):
            socket.sendTextMessage(json.dumps({"accepted": False, "reason": "项目目录已变化，请在电脑重新授权"}))
            return
        command = [get_terminal_shell()] if kind == "shell" else [executable("codex")]
        if not command[0]:
            socket.sendTextMessage(json.dumps({"accepted": False, "reason": "电脑未找到 Codex CLI"}))
            return
        if sys.platform == "win32" and kind == "codex" and command[0].lower().endswith((".cmd", ".bat")):
            command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", command[0]]
        owner = self.parent()
        previous = owner.tab_widget.currentWidget()
        focused = owner.active_terminal
        name = (folder.name or str(folder)) + (" · Codex" if kind == "codex" else " · Shell")
        index = owner._add_new_tab(tab_name=name, tab_cwd=str(folder))
        term = owner.tab_terminals[index][0]
        term._phone_created = True
        term.start_process(command, cwd=str(folder))
        if previous is not None and owner.tab_widget.indexOf(previous) >= 0:
            owner.tab_widget.setCurrentWidget(previous)
            if focused is not None and owner._owns_terminal(focused):
                owner.active_terminal = focused
                focused.setFocus()
        self.pending_launch = (socket, key, term, time.monotonic() + 10)
        self.check_launch()

    def check_launch(self):
        if not self.pending_launch:
            return
        socket, key, term, limit = self.pending_launch
        if (not self.permits_launch(socket, key) or sip.isdeleted(term)
                or not self.parent()._owns_terminal(term) or time.monotonic() > limit):
            self.finish_launch(False)
        elif term.is_starting():
            self.launch_timer.start(80)
        else:
            self.finish_launch(term.is_running())

    def finish_launch(self, ok):
        self.launch_timer.stop()
        socket, _, term, _ = self.pending_launch
        self.pending_launch = None
        if socket is not self.phone or socket not in self.clients:
            return
        if ok:
            self.selected = secrets.token_hex(12)
            if not self.targets:
                self.terminal = term
                self.primary = self.selected
            self.targets[self.selected] = (self.parent(), term, term._backend)
            self.sync_watches()
            self.refresh_if_active()
            socket.sendTextMessage(json.dumps({"accepted": True, "created": self.selected}))
        else:
            socket.sendTextMessage(json.dumps({"accepted": False, "reason": "未接入新终端，请检查电脑端状态"}))

    def change_scope(self, enabled):
        if not self.valid():
            self.reject()
            return
        self.control.setChecked(False)
        self.rebuild_scope(enabled)

    def rebuild_scope(self, enabled):
        # Resolve the first pane before enumerating the remaining panes.
        self.attach_started_terminal()
        self.selected = self.primary
        self.targets = {k: v for k, v in self.targets.items() if k == self.primary}
        if enabled:
            for owner in QApplication.topLevelWidgets():
                if not isinstance(owner, type(self.parent())):
                    continue
                for panes in getattr(owner, "tab_terminals", {}).values():
                    for term in panes:
                        if term is self.terminal or sip.isdeleted(term):
                            continue
                        candidate = (owner, term, term._backend)
                        if self.target_valid(candidate):
                            self.targets[secrets.token_hex(12)] = candidate
        if self.targets and self.selected not in self.targets:
            self.selected = next(iter(self.targets))
        self.update_label()
        if self.approved or self.persistent:
            self.sync_watches()
        self.refresh_if_active()

    def refresh_if_connected(self):
        if self.approved and self.phone is not None:
            self.refresh()

    def refresh_if_active(self):
        if self.approved:
            self.last = None
            self.refresh()

    def prune(self):
        for key, target in list(self.targets.items()):
            if key != self.primary and not self.target_valid(target):
                self.unwatch(key)
                del self.targets[key]
        if self.selected not in self.targets and self.selected != self.primary:
            self.selected = next(iter(self.targets), self.primary)
            self.control.setChecked(False)
            self.update_label()

    def hide_sharing(self):
        if not (self.approved or self.persistent):
            return
        if self.sharing_badge is None:
            self.sharing_badge = QPushButton(label("手机共享中", "Phone sharing active"))
            self.sharing_badge.setToolTip(t("menu.mobile_terminal"))
            self.sharing_badge.clicked.connect(self.restore_window)
            self.parent().statusBar().addPermanentWidget(self.sharing_badge)
            self.destroyed.connect(self.sharing_badge.deleteLater)
        badge = label("手机共享中", "Phone sharing active")
        name = self.nickname.text().strip() or str(self.server.serverPort() or self.primary[:4])
        self.sharing_badge.setText(badge + " · " + name.replace("&", "&&"))
        self.sharing_badge.show()
        self.hide()

    def restore_window(self):
        if self.sharing_badge is not None:
            self.sharing_badge.hide()
        self.show()
        self.raise_()
        self.activateWindow()

    def forget(self):
        expected = self.settings_hash
        self.stop()
        try:
            if expected and self.device_file.exists():
                if json.loads(self.device_file.read_text())["hash"] != expected:
                    raise ValueError("Pairing changed")
            self.device_file.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError):
            self.revoke.setEnabled(False)
            self.status.setText(label("已停止共享，移除失败。请重新打开窗口核对配对。", "Sharing stopped. Reopen to check the pairing."))
            return
        self.reject()

    def remember_device(self):
        try:
            save_device(self.device_file.with_name("last-device.json"), {"file": self.device_file.name})
        except OSError:
            logger.warning("Could not remember last shared phone")

    def open_saved(self):
        if not self.valid():
            self.reject()
            return
        try:
            record = json.loads(self.device_file.read_text())
            available = list(dict.fromkeys(addresses()))
            host = matching_address(record["host"], available, self.preferred_host)
            if self.selected_host in available and network_kind(self.selected_host) == network_kind(record["host"]):
                host = self.selected_host
            if not host:
                self.host.clear()
                self.host.addItems(available)
                self.status.setText(label("请选择与原配对同类的网络地址，再点共享。",
                                          "Select an address on the original network type, then share again."))
                return
            digest = record["hash"]
            if not isinstance(digest, str) or len(digest) != 64 or not digest.isascii():
                raise ValueError("Invalid pairing record")
            if digest != self.settings_hash:
                raise ValueError("Pairing changed")
            configure_tls(self.server, host, record)
            if not self.server.listen(QHostAddress(host), record["port"]):
                raise OSError("Port unavailable")
            if host != record["host"]:
                record["host"] = host
                save_device(self.device_file, record)
            self.device_hash = digest
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            self.server.close()
            self.status.setText(label("请检查原网络和端口，或撤销设备后重新配对。", "Check the original address and port or revoke and pair again."))
            return
        # Refresh the list at share time, using the restored or edited permissions.
        self.rebuild_scope(self.multiple.isChecked())
        self.persistent = True
        self.remember_device()
        self.update_device_label()
        if self.host.findText(host) < 0:
            self.host.addItem(host)
        self.host.setCurrentText(host)
        self.host.setEnabled(False)
        self.start.hide()
        self.resume.hide()
        self.remember.hide()
        self.sync_watches()
        self.advertise()
        self.wait_for_phone()
        self.timer.start(500)

    def advertise(self):
        if self.advertisement:
            self.advertisement.close()
        host = self.server.serverAddress().toString()
        cert = self.server.sslConfiguration().localCertificate()
        pin = hashlib.sha256(bytes(cert.toDer())).hexdigest()
        self.advertisement = Advertisement(host, self.server.serverPort(), pin, network_kind(host))
        self.network_timer.start(8000)

    def check_address(self):
        if not self.persistent or self.phone is not None or not self.valid():
            return
        available = list(addresses())
        old = self.host.currentText()
        if self.server.isListening() and old in available:
            return
        host = matching_address(old, available, self.preferred_host)
        if self.server.isListening():
            self.server.close()
            self.advertisement.close()
        if not host:
            self.status.setText(label("等待原网络恢复，或停止共享后手动选择地址。",
                                      "Waiting for the original network. Stop sharing to choose another address."))
            return
        try:
            record = json.loads(self.device_file.read_text())
            if record["hash"] != self.device_hash:
                self.reject()
                return
            if not self.server.listen(QHostAddress(host), record["port"]):
                raise OSError("Port unavailable")
            record["host"] = host
            save_device(self.device_file, record)
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            self.server.close()
            self.status.setText(label("恢复共享失败，将重试。", "Cannot restore sharing. Retrying."))
            return
        if self.host.findText(host) < 0:
            self.host.addItem(host)
        self.host.setCurrentText(host)
        self.update_device_label()
        self.advertise()
        self.wait_for_phone()

    def wait_for_phone(self):
        self.hide_button.show()
        self.deadline = float("inf")
        self.last = None
        self.approved = False
        self.status.setText(label("等待手机连接。点 × 隐藏，保持共享。", "Waiting for phone. × hides this window and keeps sharing."))

    def listen(self):
        if not self.valid():
            self.reject()
            return
        host = self.host.currentText()
        try:
            self.identity = new_identity(host)
            pin = configure_tls(self.server, host, self.identity)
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
        self.resume.hide()
        # A new QR invitation must never inherit another device's permissions.
        if self.device_file.exists() or self.settings_hash:
            self.settings_hash = None
            self.device_file = new_device_file()
            self.nickname.clear()
            self.revoke.hide()
            self.remember.show()
            self.update_device_label()
            self.multiple.setChecked(False)
            self.control.setChecked(False)
            self.control.setEnabled(False)
        self.status.setText(label("请用手机扫码，5 分钟内有效。", "Scan with the phone within 5 minutes."))
        self.deadline = time.monotonic() + 300
        self.timer.start(500)

    def accept_phone(self):
        socket = self.server.nextPendingConnection()
        if socket is None:
            return
        socket.setParent(self)
        if len(self.clients) >= 4 or not (self.secret or self.persistent):
            socket.abort()
            socket.deleteLater()
            return
        self.clients.add(socket)
        socket.setMaxAllowedIncomingFrameSize(8192)
        socket.setMaxAllowedIncomingMessageSize(8192)
        socket.disconnected.connect(lambda: self.drop(socket))
        socket.textMessageReceived.connect(lambda raw: self.receive(socket, raw))
        socket.binaryMessageReceived.connect(lambda payload: self.receive_image(socket, payload))
        timeout = QTimer(socket)
        timeout.setSingleShot(True)
        timeout.timeout.connect(lambda: socket.abort() if socket is not self.phone else None)
        timeout.start(8000)

    def drop(self, socket):
        self.clients.discard(socket)
        socket.deleteLater()
        if self.phone is socket:
            self.cancel_image()
            self.phone = None
            if self.persistent:
                self.wait_for_phone()
            else:
                self.reject()

    def can_control(self, socket, key):
        return (self.approved and self.control.isChecked() and socket is self.phone
                and socket in self.clients and self.valid() and time.monotonic() < self.deadline
                and self.selected == key)

    def permits(self, socket, key):
        return (self.can_control(socket, key) and key in self.targets
                and self.target_valid(self.targets[key]))

    def permits_launch(self, socket, key):
        return (self.launch.isChecked() and self.can_control(socket, key)
                and (not self.targets or (key in self.targets and self.target_valid(self.targets[key]))))

    def cancel_image(self):
        if self.image_job is None:
            return
        future, socket, _ = self.image_job
        self.image_timer.stop()
        self.image_job = None
        future.add_done_callback(discard_image)
        if socket is self.phone and socket in self.clients:
            socket.sendTextMessage('{"accepted":false}')

    def image_target_is_local(self, key):
        owner, term, backend = self.targets[key]
        ssh = getattr(owner, "_ssh_args_under", None)
        return not (getattr(term, "_ssh_recovery", None)
                    or (ssh and ssh(getattr(backend, "_child_pid", None))))

    def receive_image(self, socket, payload):
        if socket is not self.phone or not self.modern:
            socket.abort()
            return
        key = self.selected
        if (not self.permits(socket, key) or self.image_job is not None or self.pending_launch
                or not TARGET_BYTES < len(payload) <= MAX_IMAGE + TARGET_BYTES
                or bytes(payload[:TARGET_BYTES]) != key.encode()):
            socket.sendTextMessage('{"accepted":false}')
            return
        term = self.targets[key][1]
        if not self.image_target_is_local(key):
            socket.sendTextMessage(json.dumps({"accepted": False, "reason": "图片仅支持本地终端"}))
            return
        future = term._get_clipboard_executor().submit(
            save_phone_image, bytes(payload[TARGET_BYTES:]), term._image_save_candidates())
        self.image_job = future, socket, key
        self.image_timer.start(40)

    def finish_image(self):
        if not self.image_job:
            return
        future, socket, key = self.image_job
        if not future.done():
            return
        self.image_job = None
        self.image_timer.stop()
        path = future.result() if not future.cancelled() and future.exception() is None else None
        reply = {"accepted": False}
        if path and self.permits(socket, key):
            term = self.targets[key][1]
            # SSH can start inside the original PTY while the worker is encoding.
            if not self.image_target_is_local(key):
                reply["reason"] = "图片仅支持本地终端"
            elif getattr(term, "_native_paste_queue", None):
                reply["reason"] = "电脑仍在粘贴，请稍后重试"
            else:
                reply["accepted"] = term._type_media_path(path, "", " ", path)
        elif not path:
            reply["reason"] = "电脑无法保存图片，请检查图片格式和磁盘空间"
        if not reply["accepted"]:
            discard_image(future)
        if socket is self.phone and socket in self.clients:
            socket.sendTextMessage(json.dumps(reply))

    def receive(self, socket, raw):
        # A sleeping host can wake after the previous phone's heartbeat
        # deadline. Only that old connection is stale, not a fresh login.
        expired = time.monotonic() >= self.deadline
        if (socket not in self.clients or not self.valid()
                or (expired and (not self.persistent or socket is self.phone))):
            socket.abort()
            return
        if len(raw) > 65536 + 256:
            socket.abort()
            return
        try:
            message = json.loads(raw)
            if not isinstance(message, dict):
                raise ValueError()
        except (ValueError, RecursionError):
            socket.abort()
            return
        if self.persistent and socket is not self.phone:
            token = message.get("resume")
            if (not isinstance(token, str) or not token.isascii() or not self.device_hash
                    or not secrets.compare_digest(hashlib.sha256(token.encode()).hexdigest(), self.device_hash)):
                socket.abort()
                return
            previous = self.phone
            self.cancel_image()
            self.phone = socket
            self.deadline = time.monotonic() + 30
            if previous is not None:
                previous.abort()
            self.modern = True
            self.last = None
            self.approve()
            return
        if self.phone is None:
            token = message.get("secret")
            if not self.secret or not isinstance(token, str) or not token.isascii() or not secrets.compare_digest(token, self.secret):
                socket.abort()
                return
            self.secret = ""
            self.phone = socket
            self.modern = message.get("v") == 2
            if not self.modern:
                self.server.close()
                self.remember.setChecked(False)
                self.remember.hide()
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
        self.prune()
        if "launch" in message:
            self.start_tab(socket, message)
            return
        if self.image_job is not None or self.pending_launch:
            socket.sendTextMessage('{"accepted":false}')
            return
        if self.approved and self.modern and "select" in message:
            choice = message.get("select")
            if isinstance(choice, str) and choice in self.targets:
                self.selected = choice
                self.update_label()
            self.refresh_if_active()
            return
        target = message.pop("target", None) if self.modern else self.primary
        if self.selected not in self.targets:
            socket.sendTextMessage('{"accepted":false}')
            return
        term = self.targets[self.selected][1]
        if self.modern and set(message) == {"paste"}:
            ok = self.permits(socket, target) and phone_paste(term, message["paste"])
            if ok and not self.echo_timer.isActive():
                self.echo_timer.start(55)
            socket.sendTextMessage(json.dumps({"accepted": ok, "reason": "需要支持整段粘贴的终端，且文字不能含控制字符"}))
            return
        data = input_bytes(message, getattr(term.screen, "_decckm", False))
        ok = bool(self.approved and self.control.isChecked() and data
                  and target == self.selected and term._write_to_backend(data))
        if ok and self.modern and not self.echo_timer.isActive():
            self.echo_timer.start(55)
        socket.sendTextMessage(json.dumps({"accepted": ok}))

    def approve(self):
        if self.phone is None or time.monotonic() >= self.deadline:
            self.reject()
            return
        if not self.persistent and self.modern and self.remember.isChecked():
            token = secrets.token_urlsafe(32)
            self.device_hash = hashlib.sha256(token.encode()).hexdigest()
            try:
                if self.device_file.exists():
                    raise FileExistsError()
                save_device(self.device_file, dict(self.identity, hash=self.device_hash,
                            host=self.host.currentText(), port=self.server.serverPort(),
                            name=self.nickname.text().strip(), settings=self.settings()))
            except OSError:
                self.remember.setChecked(False)
                self.status.setText(label("保存失败，可重新点击允许进行临时配对。", "Save failed. Approve again for temporary pairing."))
                return
            self.persistent = True
            self.settings_hash = self.device_hash
            self.remember_device()
            self.advertise()
            self.revoke.show()
            self.phone.sendTextMessage(json.dumps({"credential": token}))
        if not self.persistent:
            self.server.close()
        self.identity = None
        self.remember.hide()
        self.approved = True
        self.update_device_label()
        self.hide_button.show()
        if self.modern:
            self.phone.setMaxAllowedIncomingFrameSize(MAX_IMAGE + TARGET_BYTES)
            self.phone.setMaxAllowedIncomingMessageSize(MAX_IMAGE + TARGET_BYTES)
        self.sync_watches()
        self.deadline = time.monotonic() + 30
        self.allow.hide()
        self.control.setEnabled(True)
        self.status.setText(label("已连接。点 × 隐藏，保持共享。", "Connected. × hides this window and keeps sharing."))
        self.refresh()

    def pane_state(self, key):
        term = self.targets[key][1]
        if getattr(term, "_last_interaction_sig", None) is not None:
            return "waiting"
        if getattr(term, "_had_output_activity", False):
            return "output"
        if getattr(term, "_pending_user_command", False):
            return "submitted"
        return "idle"

    def refresh(self):
        if self.persistent and self.phone is not None and time.monotonic() >= self.deadline:
            self.phone.abort()
            return
        if not self.valid() or time.monotonic() >= self.deadline:
            self.reject()
            return
        self.attach_started_terminal()
        if not self.approved or self.phone is None or self.phone.bytesToWrite() > 65536:
            return
        self.prune()
        waiting = self.selected not in self.targets
        if waiting:
            screen = label("已连接电脑，等待终端启动。", "Connected. Waiting for a terminal to start.")
            cursor = None
        else:
            term = self.targets[self.selected][1]
            if not term._screen_lock.acquire(blocking=False):
                return
            try:
                screen, cursor = phone_screen(term.screen, self.modern)
            finally:
                term._screen_lock.release()
        frame = {"screen": screen, "control": self.control.isChecked() and not waiting}
        if self.modern:
            frame["computer"] = self.computer_name
            if self.advertisement and self.advertisement.dns:
                frame["magicDNS"] = self.advertisement.dns
            frame["cursor"] = cursor
            frame["events"] = list(self.events)
            frame["images"] = not waiting and not getattr(term, "_ssh_recovery", None)
            if waiting:
                frame["waiting"] = True
            frame["target"] = self.selected
            frame["panes"] = [{"id": key, "name": self.name(key), "state": self.pane_state(key)}
                              for key in self.targets]
            frame["projects"] = ([{"id": key, "name": str(path)} for key, path in self.projects.items()]
                                 if self.launch.isChecked() and self.control.isChecked() else [])
            self.update_label()
        state = frame
        if state != self.last:
            self.last = state
            self.phone.sendTextMessage(json.dumps(frame, ensure_ascii=False))

    def stop(self):
        self.network_timer.stop()
        if self.advertisement:
            self.advertisement.close()
            self.advertisement = None
        self.hide_button.hide()
        if self.sharing_badge is not None:
            self.sharing_badge.hide()
        self.echo_timer.stop()
        self.launch_timer.stop()
        self.pending_launch = None
        self.cancel_image()
        for key in list(self.watches):
            self.unwatch(key)
        self.timer.stop()
        self.persistent = False
        self.settings_hash = None
        self.device_hash = ""
        self.secret = ""
        self.phone = None
        self.approved = False
        self.server.close()
        self.last = None
        for socket in list(self.clients):
            socket.abort()


def show_pairing(owner, *, quick_start=False):
    for window in QApplication.topLevelWidgets():
        if isinstance(window, Pairing) and (window.isVisible() or window.approved or window.persistent):
            window.restore_window()
            return
    term = owner._current_active_terminal()
    if term is None or not term.isVisible():
        term = getattr(owner, "terminal", None)
    if term is not None and (sip.isdeleted(term) or not owner._owns_terminal(term)):
        term = None
    path = preferred_device_file(quick_start=True) if quick_start else None
    dialog = Pairing(owner, term, path)
    if path and dialog.valid():
        dialog.open_saved()
        if dialog.persistent:
            dialog.hide_sharing()
            return
    dialog.show()
