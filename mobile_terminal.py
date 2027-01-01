"""Explicitly enabled, pinned mobile access to shared terminals."""
from collections import deque
import math
from terminal_turn import DESKTOP, InputTurn, phone_write
import datetime as dt
import hashlib
import ipaddress
import os
from pathlib import Path
import tempfile
import json
import re
import secrets
import sys
import time
import unicodedata

from PyQt6 import sip
from PyQt6.QtCore import QPoint, Qt, QTimer, QSysInfo, QSettings, QProcess
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt6.QtNetwork import (QHostAddress, QNetworkInterface, QSslCertificate,
                             QSslConfiguration, QSslKey, QSsl, QSslSocket)
from PyQt6.QtWebSockets import QWebSocketServer
from PyQt6.QtWidgets import (QAbstractItemView, QHeaderView, QTableWidget, QTableWidgetItem, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QLabel, QLineEdit, QMenu, QMessageBox,
                             QHBoxLayout, QListWidget, QListWidgetItem, QPushButton, QTabWidget, QVBoxLayout, QWidget, QWidgetAction)

from app_logging import get_logger
from mobile_discovery import Advertisement, ping_route, tailscale_binary, transport_path
import mobile_keys
from mobile_lock import LockMonitor
from mobile_output import screen_colors, scrollback_page
from i18n import get_language, t

logger = get_logger(__name__)


def label(zh, en):
    return zh if get_language().startswith("zh") else en


# Session-only activity, shared across windows. Only UI-generated event
# descriptions and the local phone label enter this bounded list.
_share_history = deque(maxlen=100)
# Separate allowlisted data. The activity list also contains user-chosen names.
_connection_events = deque(maxlen=100)


def connection_report():
    return "Stellar Terminal · UTC\n" + "\n".join(_connection_events)


def cleanup_event(action, title):
    _share_history.appendleft(f"{dt.datetime.now():%H:%M:%S}  ·  {title}  ·  {action}")


def show_share_history(owner):
    dialog = QDialog(owner)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.setWindowTitle(label("共享操作记录", "Sharing history"))
    dialog.resize(560, 360)
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel(label("本次应用运行期间 · 最近 100 条 · 不记录命令和输出",
                                  "This app session · Last 100 events · No commands or output")))
    rows = QListWidget()
    layout.addWidget(rows)
    clear = QPushButton(label("清空记录", "Clear history"))
    layout.addWidget(clear)
    copy = QPushButton(label("复制脱敏连接诊断", "Copy anonymized connection diagnostics"))
    layout.addWidget(copy)
    copy.clicked.connect(lambda: QApplication.clipboard().setText(connection_report()))
    last = None

    def refresh():
        copy.setEnabled(bool(_connection_events))
        nonlocal last
        current = tuple(_share_history)
        if current == last:
            return
        last = current
        rows.clear()
        rows.addItems(list(current) or [label("暂无记录", "No activity yet")])
        clear.setEnabled(bool(current))

    def clear_history():
        _share_history.clear()
        _connection_events.clear()
        refresh()

    clear.clicked.connect(clear_history)
    timer = QTimer(dialog, interval=750)
    timer.timeout.connect(refresh)
    timer.start()
    refresh()
    dialog.show()
    return dialog


_TAILSCALE = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_LAN = tuple(map(ipaddress.ip_network, ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "fd00::/8")))


def addresses():
    # Preserve IPv4 defaults for existing clients. Only offer private unicast
    # addresses, never wildcard, public IPv6 or interface-scoped link-local.
    available = []
    for address in QNetworkInterface.allAddresses():
        ip = ipaddress.ip_address(address.toString().split("%")[0])
        if any(ip in net for net in _TAILSCALE + _LAN):
            available.append(ip)
    for ip in sorted(available, key=lambda addr: addr.version):
        yield str(ip)


def endpoint_label(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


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


def viewed_device_file():
    try:
        name = json.loads(pairing_file().with_name("last-viewed.json").read_text())["file"]
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return next((path for path in paired_files() if path.name == name), None)


def network_kind(host):
    ip = ipaddress.ip_address(host)
    if ip.is_loopback:
        return "loopback"
    return "tailscale" if any(ip in net for net in _TAILSCALE) else "lan"


def matching_address(original, available, preferred=None):
    if original in available:
        return original
    choices = list(dict.fromkeys(ip for ip in available if network_kind(ip) == network_kind(original)))
    if preferred in choices:
        return preferred
    same_family = [ip for ip in choices if ipaddress.ip_address(ip).version == ipaddress.ip_address(original).version]
    choices = same_family or choices
    return choices[0] if len(choices) == 1 else None


def new_device_file():
    return pairing_file().with_name(f"phone-{secrets.token_hex(12)}.json")


def saved_phone_label(path):
    try:
        record = json.loads(path.read_text())
        name = record.get("name") or label("手机", "Phone")
        return f"{name} · {endpoint_label(record['host'], record['port'])}"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return label("无法读取配对 ", "Unreadable pairing ") + path.stem[-6:]


# An independent deny flag survives failures of the pairing file. Never store
# credentials or permission grants here. A storage error must not enable access.
_pending_reviews = set()


def safety_store():
    return QSettings("StellarTerminal", "PhoneSharingSafety")


def review_key(path):
    return "review/" + hashlib.sha256(os.fsencode(path.absolute())).hexdigest()


def requires_review(path):
    key = review_key(path)
    store = safety_store()
    return key in _pending_reviews or store.contains(key) or store.status() != QSettings.Status.NoError


def mark_review(path, required):
    key = review_key(path)
    store = safety_store()
    if required:
        _pending_reviews.add(key)
        store.setValue(key, True)
    else:
        store.remove(key)
    store.sync()
    if store.status() != QSettings.Status.NoError:
        return False
    if not required:
        _pending_reviews.discard(key)
    return True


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
PHOTO_HEADER = 20  # STI1 and a per-delivery UUID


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


def phone_input_program(term):
    """Only send a known program category, never a command line or path."""
    if getattr(term, "_ssh_recovery", None) is not None:
        return "ssh"
    fd = getattr(getattr(term, "_backend", None), "_master_fd", None)
    if not isinstance(fd, int) or fd < 0 or not hasattr(os, "tcgetpgrp"):
        return None
    try:
        group = os.tcgetpgrp(fd)
        if group <= 0:
            return None
        from task_guard import process_image
        name = os.path.basename(process_image(group) or "").lower()
    except (OSError, AttributeError, ValueError):
        return None
    if name in {"codex", "claude", "gemini", "opencode", "agy", "ssh"}:
        return name
    if name in {"vim", "nvim", "vi", "nano", "emacs", "vim.basic", "vim.tiny"}:
        return "editor"
    if name in {"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "pwsh", "nu"}:
        return "shell"
    # A launcher such as node, or tmux, may host different programs.
    return None


def codex_profile(preset):
    """Recognize desktop launch recipes, never evaluate shell text or load project files."""
    lines = preset.get("commands") if isinstance(preset, dict) else None
    if (not isinstance(lines, list) or not lines or len(lines) > 4
            or not all(isinstance(x, str) and len(x) <= 256 and x.isascii()
                       and "\n" not in x and "\r" not in x for x in lines)):
        return
    steps = [line.strip() for line in lines]
    if steps[0] in ("zsh", "bash", "sh"):
        steps.pop(0)
    if not steps:
        return
    args = steps.pop().split()
    full = args == ["codex", "--sandbox", "danger-full-access", "--ask-for-approval", "on-request"]
    if not full and args != ["codex"]:
        return
    env = {}
    for step in steps:
        match = re.fullmatch(r"export (https?_proxy)=(http://(?:127\.0\.0\.1|localhost):([1-9][0-9]{0,4})/?)", step)
        if not match or int(match[3]) > 65535 or match[1] in env or os.name != "posix":
            return
        env[match[1]] = match[2]
    if env and (len(env) != 2 or env["http_proxy"] != env["https_proxy"]):
        return
    if full or env:
        return env, args[1:]


def preset_shell_directory(backend):
    # A nested shell may be in a different directory. Never authorize an execution
    # using the parent shell's path or a cached cwd after a failed lookup.
    from terminal_widget import _cwd_via_native
    try:
        pid = backend._child_pid
        if pid and os.tcgetpgrp(backend._master_fd) == pid:
            return _cwd_via_native(pid)
    except (OSError, AttributeError, TypeError, ValueError):
        pass
    return None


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


def _relay_components():
    # A managed desktop may deny access to individual optional source files.
    # Do not import the SSH manager while merely building a terminal toolbar.
    try:
        import mobile_relay
        import relay_maintenance
        from mobile_relay_ui import RelayPage
    except (OSError, ModuleNotFoundError) as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name not in {
                "mobile_relay", "mobile_relay_ui", "relay_maintenance"}:
            raise
        logger.warning("Relay management unavailable (%s). Check installation and file access.", type(exc).__name__)
        return None, None, None
    return mobile_relay, relay_maintenance, RelayPage


class Pairing(QDialog):
    def __init__(self, owner, terminal, device_file=None):
        super().__init__(owner)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(label("手机共享", "Phone sharing"))
        self.terminal = terminal
        self.await_first_pane = terminal is None and not getattr(owner, "tab_terminals", {})
        self.events = []
        self.watches = {}
        self.seen_output = {}
        self.input_owner = object()
        self.last_action = None
        self.project_group_key = secrets.token_bytes(16)
        self.primary = secrets.token_hex(12)
        self.selected = self.primary
        self.targets = {}
        if terminal is not None and terminal.is_running():
            self.targets[self.primary] = (owner, terminal, terminal._backend)
        self.multiple = QCheckBox(label("同时共享当前已运行的所有窗口和窗格（含 SSH）",
                                        "Include all currently running windows and panes (including SSH)"))
        self.same_project = QCheckBox(label("仅添加与当前窗格启动目录相同的已运行窗格",
                                           "Limit additional running panes to the same start folder"))
        self.same_project.setEnabled(False)
        self.multiple.toggled.connect(self.same_project.setEnabled)
        self.multiple.toggled.connect(self.change_scope)
        self.same_project.toggled.connect(lambda: self.change_scope(self.multiple.isChecked()))
        self.window_list = QCheckBox(label("共享窗口列表（含未启动的项目名称）",
                                            "Share window list, including inactive project names"))
        self.window_list.setEnabled(False)
        self.multiple.toggled.connect(self.window_list.setEnabled)
        self.window_list.toggled.connect(self.window_list_changed)
        self.followed = {}
        self.follow = QCheckBox(label("自动共享后续新建的本地终端", "Automatically share new local terminals"))
        self.follow_ssh = QCheckBox(label("同时共享后续新建的 SSH 连接", "Include new SSH connections"))
        self.follow_ssh.setEnabled(False)
        self.follow.toggled.connect(self.follow_changed)
        self.follow_ssh.toggled.connect(self.follow_changed)
        self.projects = {}
        self.window_paths = {}
        self.background_grants = {}
        self._background_busy = False
        self.background_check_at = 0.0
        self.background_check_pending = False
        self.background_button = QPushButton(label("授权管理后台终端…", "Grant background access…"))
        self.background_button.clicked.connect(self.grant_background)
        self.launch = QCheckBox(label("允许从手机新建终端或启动 Codex", "Allow new terminals and Codex from phone"))
        self.codex_profiles = QCheckBox(label("允许使用电脑端 Codex 启动预设", "Allow desktop Codex launch presets"))
        self.codex_full = QCheckBox(label("允许完全访问预设（可访问电脑文件和网络）",
                                        "Allow full access presets (computer files and network)"))
        self.codex_profiles.hide()
        self.codex_full.hide()
        self.codex_profiles.toggled.connect(self.codex_profiles_changed)
        self.codex_full.toggled.connect(self.refresh_if_active)
        self.launch.setEnabled(False)
        self.launch.toggled.connect(self.launch_changed)
        self.project_picker = QPushButton(label("添加可启动的项目目录…", "Add project folder…"))
        self.project_picker.setAutoDefault(False)
        self.project_picker.clicked.connect(self.choose_project)
        self.project_picker.hide()
        self.add_windows = QPushButton(label("授权当前窗口目录…", "Authorize open folders…"))
        self.add_windows.setAutoDefault(False)
        self.add_windows.clicked.connect(self.authorize_open_folders)
        self.add_windows.hide()
        self.add_windows.setEnabled(False)
        self.multiple.toggled.connect(lambda on: self.add_windows.setEnabled(on and self.window_list.isChecked()))
        self.window_list.toggled.connect(lambda on: self.add_windows.setEnabled(on and self.multiple.isChecked()))
        self.saved_projects = None
        self.project_names = QComboBox()
        self.project_names.setMaximumWidth(460)
        self.project_names.currentTextChanged.connect(self.project_names.setToolTip)
        self.project_names.hide()
        self.remove_folder = QPushButton(label("移除所选目录", "Remove selected folder"))
        self.remove_folder.setAutoDefault(False)
        self.remove_folder.clicked.connect(self.remove_project)
        self.remove_folder.hide()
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
        self.connection_id = None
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
        self.reset_stream({})
        self.identity = None
        self.last = None
        self._last_screen_key = None
        self.deadline = 0.0
        self.image_job = None
        self.image_timer = QTimer(self)
        self.image_timer.timeout.connect(self.finish_image)
        self.timer = QTimer(self)
        self._unchanged_since = time.monotonic()
        self.timer.timeout.connect(self.refresh)
        self.echo_timer = QTimer(self)
        self.echo_timer.setSingleShot(True)
        self.echo_timer.timeout.connect(self.refresh_if_connected)
        self.wheel_tail = QTimer(self)
        self.wheel_tail.setSingleShot(True)
        self.wheel_tail.timeout.connect(self.refresh_if_connected)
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
        self.qr.hide()
        self.status = QLabel(label("选择手机可访问的局域网或 Tailscale 地址。", "Choose a LAN or Tailscale address reachable by your phone."))
        self.allow = QPushButton(label("核对一致，允许查看", "Codes match · Allow viewing"))
        self.allow.setAutoDefault(False)
        self.allow.clicked.connect(self.approve)
        self.allow.hide()
        self.control = QCheckBox(label("允许手机在所有共享窗格输入和执行命令（含 SSH）", "Allow commands in all shared panes, including SSH"))
        self.scrollback = QCheckBox(label("允许读取回滚历史（含共享前的输出）",
                                         "Allow scrollback, including output before sharing"))
        self.scrollback.toggled.connect(self.history_changed)
        self.share_presets = QCheckBox(label("共享项目和全局快捷命令（含命令内容）",
                                            "Share project and global presets, including their contents"))
        self.share_presets.setEnabled(False)
        self.share_presets.toggled.connect(self.refresh_if_active)
        self.control.setEnabled(False)
        self.control.toggled.connect(self.refresh_if_active)
        self.control.toggled.connect(self.cancel_image)
        self.control.toggled.connect(self.input_permission)
        self.last_location = None
        self.latency_ms = None
        self.probe = None
        self.probe_timer = QTimer(self, interval=5000)
        self.probe_timer.timeout.connect(self.measure_latency)
        self.settings_warning = QLabel()
        self.settings_warning.setWordWrap(True)
        self.settings_warning.hide()
        self.retry_save = QPushButton(label("重试保存设置", "Retry saving settings"))
        self.retry_save.setAutoDefault(False)
        self.retry_save.hide()
        self.retry_save.clicked.connect(self.save_settings)
        self.retry_timer = QTimer(self, singleShot=True)
        self.retry_timer.timeout.connect(self.save_settings)
        self.save_attempts = 0
        self.save_error = ""
        self.autostart = QCheckBox(label("启动应用时自动向此手机共享", "Share with this phone when the app starts"))
        self.autostart.setToolTip(label("使用启动时的主窗口及此手机保存的权限。", "Uses the first window and this phone’s saved permissions."))
        self.duration = QComboBox()
        self.duration.setAccessibleName(label("共享时长", "Sharing duration"))
        for minutes, text in ((0, label("持续共享", "Until stopped")), (30, label("30 分钟", "30 minutes")),
                              (60, label("1 小时", "1 hour")), (240, label("4 小时", "4 hours"))):
            self.duration.addItem(text, minutes)
        self.expires_at = self.monotonic_end = None
        self.temporary_read_only = False
        self.end_reason = "stopped"
        self.expiry_label = QLabel()
        self.expiry_label.setWordWrap(True)
        self._relay, self._maintenance, self._relay_page_type = _relay_components()
        self._unmanaged_routes = False
        self.relay_routes = []
        self.relay_hops = {}
        self.next_maintenance = 0
        self.restore_settings()
        self.duration.currentIndexChanged.connect(self.change_duration)
        self.autostart.setVisible(bool(self.settings_hash))
        self.autostart.toggled.connect(self.save_settings)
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
        access_options = (self.multiple, self.control, self.launch, self.codex_profiles, self.codex_full, self.follow, self.follow_ssh,
                          self.scrollback, self.share_presets, self.same_project, self.window_list)
        for option in access_options:
            option.toggled.connect(self.save_settings)
        self.expiry_prompt = None
        for option in access_options:
            option.toggled.connect(self.publish_state)
            option.toggled.connect(self.log_permissions)
        self.nickname.editingFinished.connect(self.publish_state)
        self.hide_button = QPushButton(label("隐藏并保持共享", "Hide and keep sharing"))
        self.hide_button.setAutoDefault(False)
        self.hide_button.clicked.connect(self.hide_sharing)
        self.hide_button.hide()
        self.close_button = QPushButton(label("关闭", "Close"))
        self.close_button.clicked.connect(self.reject)
        self.close_button.setAutoDefault(False)
        self.build_pages(layout)
        if not self.host.count():
            self.start.setEnabled(False)
            self.status.setText(label("未找到局域网地址，请连接 Wi-Fi 后重试。", "No private address found. Connect to Wi-Fi and retry."))

    def build_pages(self, layout):
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.devices)
        self.pair_another = QPushButton(label("用二维码配对新设备…", "Pair another device via QR code…"))
        self.pair_another.setAutoDefault(False)
        self.pair_another.clicked.connect(self.open_new_pairing)
        self.pair_another.hide()
        layout.addWidget(self.pair_another)
        layout.addWidget(self.status)
        self.pages = QTabWidget()
        layout.addWidget(self.pages)

        def page(title):
            body = QWidget()
            self.pages.addTab(body, title)
            column = QVBoxLayout(body)
            column.setSpacing(10)
            return column

        connection = page(label("连接", "Connection"))
        for widget in (self.host, self.resume, self.start, self.qr, self.remember, self.allow, self.autostart):
            connection.addWidget(widget)
        self.route_process = None
        self.transport = ""
        self.next_path_sample = 0
        self.route_button = QPushButton(label("尝试 Tailscale 直连", "Try a direct Tailscale connection"))
        self.route_button.setAutoDefault(False)
        self.route_button.clicked.connect(self.try_direct)
        self.route_result = QLabel()
        self.route_result.setWordWrap(True)
        self.route_status = QLabel()
        self.route_status.setWordWrap(True)
        for widget in (self.route_status, self.route_button, self.route_result):
            widget.hide()
            connection.addWidget(widget)
        self.permission_note = QLabel(self.permission_text())
        self.permission_note.setWordWrap(True)
        duration_row = QHBoxLayout()
        duration_row.addWidget(QLabel(label("共享时长", "Sharing duration")))
        duration_row.addWidget(self.duration, 1)
        connection.addLayout(duration_row)
        self.extensions = []
        for minutes, caption in ((15, label("+15 分钟", "+15 min")), (60, label("+1 小时", "+1 hour"))):
            button = QPushButton(caption)
            button.setAutoDefault(False)
            button.clicked.connect(lambda _, value=minutes: self.extend_duration(value))
            button.hide()
            duration_row.addWidget(button)
            self.extensions.append(button)
        connection.addWidget(self.expiry_label)
        connection.addWidget(self.permission_note)
        self.startup_note = QLabel()
        self.startup_note.setWordWrap(True)
        connection.addWidget(self.startup_note)
        self.once = QPushButton(label("仅本次共享", "Share this time only"))
        self.disable_and_stop = QPushButton(label("停止并关闭自动共享", "Stop and disable automatic sharing"))
        for button in (self.once, self.disable_and_stop):
            button.setAutoDefault(False)
            connection.addWidget(button)
        self.once.clicked.connect(lambda: self.autostart.setChecked(False))
        self.disable_and_stop.clicked.connect(self.stop_and_disable)
        self.update_startup_note()
        connection.addStretch()
        permissions = page(label("共享与权限", "Permissions"))
        for widget in (self.target_label, self.multiple, self.same_project, self.window_list, self.follow, self.follow_ssh, self.scrollback, self.control, self.share_presets, self.launch, self.codex_profiles, self.codex_full, self.project_names, self.background_button):
            permissions.addWidget(widget)
        folders = QHBoxLayout()
        folders.addWidget(self.project_picker)
        folders.addWidget(self.remove_folder)
        permissions.addLayout(folders)
        permissions.addWidget(self.add_windows)
        permissions.addStretch()
        devices = page(label("手机管理", "Phones"))
        devices.addWidget(QLabel(label("当前手机备注", "Current phone name")))
        devices.addWidget(self.nickname)
        devices.addWidget(QLabel(label("所有手机 · 双击管理", "All phones · Double-click to manage")))
        self.overview = QListWidget()
        self.overview.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.overview.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.overview.itemActivated.connect(lambda item: self.open_phone(Path(item.data(Qt.ItemDataRole.UserRole))))
        devices.addWidget(self.overview)
        self.all_devices = QPushButton(label("全部手机操作", "All phone controls"))
        self.all_devices.setAutoDefault(False)
        self.all_devices.setMenu(management_menu(self.all_devices, self))
        devices.addWidget(self.all_devices)
        devices.addWidget(self.revoke)
        if self._relay_page_type is None:
            self.relay_page = QLabel(label(
                "中继组件缺失或无法读取，已停用中继管理和自动维护。请检查安装文件或联系管理员。",
                "Relay components are missing or inaccessible. Management and automatic maintenance "
                "are disabled. Check the installation or contact your administrator."))
            self.relay_page.setWordWrap(True)
        else:
            self.relay_page = self._relay_page_type(self, label)
        self.pages.addTab(self.relay_page, label("中继", "Relays"))
        self.pages.currentChanged.connect(self.update_overview)
        layout.addWidget(self.settings_warning)
        layout.addWidget(self.retry_save)
        buttons = QHBoxLayout()
        buttons.addWidget(self.hide_button)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)

    def update_overview(self):
        if self.pages.currentIndex() != 2:
            return
        self.overview.clear()
        active = {w.device_file: w for w in sharing_windows()}
        for path in dict.fromkeys([*active, *paired_files()]):
            window = active.get(path)
            if window:
                title = window.state_label() + " · " + window.phone_name()
                details = window.summary()
            else:
                title = label("未共享 · ", "Not sharing · ") + saved_phone_label(path)
                details = title
            item = QListWidgetItem(title)
            item.setToolTip(details)
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            self.overview.addItem(item)
            if path == self.device_file:
                self.overview.setCurrentItem(item)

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
        self.devices.setToolTip(title)
        short_title = self.devices.fontMetrics().elidedText(title, Qt.TextElideMode.ElideMiddle, 350)
        self.devices.setText(short_title.replace("&", "&&") + label(" · 管理手机", " · Manage phones"))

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
                title += " · " + window.state_label()
            action = self.device_menu.addAction(title.replace("&", "&&"))
            action.setEnabled(window is not self)
            action.triggered.connect(lambda _, chosen=path: self.open_phone(chosen))
        self.device_menu.addSeparator()
        self.device_menu.addAction(label("配对另一部手机…", "Pair another phone…"),
                                   self.open_new_pairing)

    def open_new_pairing(self):
        self.open_phone(new_device_file())

    def open_phone(self, path):
        for window in QApplication.topLevelWidgets():
            if (isinstance(window, Pairing) and window.device_file == path
                    and (window.isVisible() or window.approved or window.persistent)):
                window.restore_window()
                return
        if self.valid():
            Pairing(self.parent(), self.terminal, path).restore_window()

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
        self._unmanaged_routes = self._relay is None and bool(record.get("relayRoutes"))
        self.relay_routes = self.saved_routes(record)
        if isinstance(record.get("name"), str):
            self.nickname.setText(record["name"])
        if requires_review(self.device_file):
            self.control.setEnabled(True)
            self.saved_projects = []
            self.settings_warning.setText(label(
                "上次保存失败，已禁用自动共享。请重新核对权限并保存。",
                "Previous save failed. Automatic sharing is blocked. Review permissions and save."))
            self.settings_warning.show()
            self.retry_save.show()
            return
        minutes = record.get("duration", 0)
        if type(minutes) is int and minutes in (30, 60, 240):
            self.duration.setCurrentIndex(self.duration.findData(minutes))
        self.autostart.setChecked(record.get("autostart") is True)
        if isinstance(record.get("host"), str):
            self.host.setCurrentText(record["host"])
        saved = record.get("settings")
        if not isinstance(saved, dict):
            saved = {}
        folders = record.get("projects")
        if folders is not None:
            self.saved_projects = []
            for folder in folders if isinstance(folders, list) else ():
                if not isinstance(folder, str):
                    continue
                path = Path(folder)
                try:
                    if (path.is_absolute() and path.resolve(strict=True) == path and path.is_dir()
                            and path not in self.saved_projects):
                        self.saved_projects.append(path)
                except (OSError, RuntimeError, ValueError):
                    continue
        self.scrollback.setChecked(record.get("scrollback") is True)
        self.follow.setChecked(record.get("follow") is True)
        self.follow_ssh.setChecked(self.follow.isChecked() and record.get("follow_ssh") is True)
        self.same_project.setChecked(record.get("same_project") is True)
        self.multiple.setChecked(saved.get("multiple") is True)
        self.window_list.setChecked(record.get("window_list") is True)
        self.control.setEnabled(True)
        self.control.setChecked(saved.get("control") is True)
        self.share_presets.setChecked(self.control.isChecked() and record.get("share_presets") is True)
        self.launch.setChecked(self.control.isChecked() and saved.get("launch") is True)
        self.codex_profiles.setChecked(self.launch.isChecked() and record.get("codex_profiles") is True)
        self.codex_full.setChecked(self.codex_profiles.isChecked() and record.get("codex_full") is True)
        if self.saved_projects is not None and folders != list(map(str, self.saved_projects)):
            self.save_settings()

    def save_settings(self):
        if not self.settings_hash:
            return
        self.retry_timer.stop()
        try:
            record = json.loads(self.device_file.read_text())
            if record["hash"] != self.settings_hash:
                raise ValueError("Pairing changed")
            options = self.settings()
            name = self.nickname.text().strip()
            updated = {"name": name, "settings": options, "duration": self.duration.currentData(), "autostart": self.autostart.isChecked(),
                       "same_project": self.same_project.isChecked(), "window_list": self.window_list.isChecked(),
                       "share_presets": self.share_presets.isChecked(),
                       "codex_profiles": self.codex_profiles.isChecked(), "codex_full": self.codex_full.isChecked(),
                       "scrollback": self.scrollback.isChecked(), "follow": self.follow.isChecked(), "follow_ssh": self.follow_ssh.isChecked()}
            if self.saved_projects is not None:
                updated["projects"] = list(map(str, self.saved_projects))
            if any(record.get(key) != value for key, value in updated.items()):
                record.update(updated)
                save_device(self.device_file, record)
                self.update_device_label()
            if requires_review(self.device_file) and not mark_review(self.device_file, False):
                raise OSError("Cannot clear permission review flag")
        except (OSError, ValueError, KeyError, TypeError):
            marked = mark_review(self.device_file, True)
            self.save_attempts += 1
            if self.save_attempts <= 3:
                self.retry_timer.start(1000 * 2 ** (self.save_attempts - 1))
            message = (label("权限未保存，已阻止自动共享。", "Settings not saved. Automatic sharing blocked.")
                       if marked else label("设置与保护标记均未保存，重启前请检查旧授权！",
                                            "Settings and safety flag could not be saved. Check old grants before restarting!"))
            self.save_error = message
            if self.retry_timer.isActive():
                message += label(" 正在重试…", " Retrying…")
            if hasattr(self, "startup_note"):
                self.update_startup_note()
            self.settings_warning.setText(message)
            self.settings_warning.show()
            self.retry_save.show()
            self.parent().statusBar().showMessage(message, 8000)
        else:
            if self.save_attempts:
                self.parent().statusBar().showMessage(label("手机共享设置已保存", "Phone sharing settings saved"), 4000)
            self.save_attempts = 0
            if hasattr(self, "startup_note"):
                self.update_startup_note()
            self.retry_save.hide()
            self.settings_warning.hide()

    @staticmethod
    def target_valid(target):
        owner, term, backend = target
        return (not sip.isdeleted(owner) and not sip.isdeleted(term)
                and not getattr(owner, "_closing_in_progress", False)
                and owner._owns_terminal(term) and term._backend is backend
                and term.is_running() and not term._cleaned_up)

    def valid(self):
        # Modern clients address individual process instances. They can remain
        # connected without a pane. Legacy clients lack a target identifier.
        if self.persistent or (self.approved and self.modern):
            return True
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
        if term is None or sip.isdeleted(term) or not self.parent()._owns_terminal(term) or not term.is_running():
            return
        ssh = is_ssh_start(term)
        if ssh and not self.follow_ssh.isChecked():
            self.terminal = None
            self.await_first_pane = False
            return
        previous = self.primary
        self.primary = secrets.token_hex(12)
        self.targets[self.primary] = (self.parent(), term, term._backend)
        if ssh:
            self.followed[self.primary] = True
        if self.selected == previous:
            self.selected = self.primary
        if self.approved or self.persistent:
            self.sync_watches()
        self.update_label()

    def input_owner_name(self, turn, names=None):
        if turn.owner is DESKTOP:
            return "电脑"
        if names is None:
            names = {}
        if not names:
            names.update((w.input_owner, w.phone_name()[:60]) for w in sharing_windows())
        return names.get(turn.owner, "其他设备")

    @staticmethod
    def window_id(owner):
        if not hasattr(owner, "_phone_window_id"):
            owner._phone_window_id = secrets.token_hex(12)
        return owner._phone_window_id

    def pane_info(self, key, *, include_input=False, names=None):
        owner, term, _ = self.targets[key]
        cwd = getattr(term, "_working_dir", None) or getattr(owner, "_window_cwd", None)
        project = Path(cwd).name if cwd else ""
        # Distinguish equally named directories without exposing absolute paths.
        project_id = hashlib.blake2s(os.fsencode(cwd), key=self.project_group_key, digest_size=12).hexdigest() if cwd else ""
        revision = getattr(term, "_output_revision", 0)
        if key == self.selected or key not in self.seen_output:
            self.seen_output[key] = revision
        ownership = {}
        # Only associate a pane with an already visible launch folder. Never
        # send a new path, infer from a basename, or resolve links on the GUI thread.
        if include_input and self.launch.isChecked() and cwd and not getattr(term, "_ssh_recovery", None):
            for folder_id, folder in self.projects.items():
                if Path(cwd) == folder:
                    ownership["launchFolder"] = folder_id
                    break
        if include_input and (turn := self.input_turn(term)):
            if turn.owner is None:
                ownership["inputState"] = "released"
            elif turn.owner is self.input_owner:
                if turn.pending:
                    ownership["inputState"] = "mine"
            else:
                ownership["inputState"] = "busy"
                ownership["inputOwner"] = self.input_owner_name(turn, names)
        return {**ownership, "id": key, "unread": "1" if self.seen_output[key] != revision else "0", "name": self.name(key), "state": self.pane_state(key),
                "session": self.session_id(key), "window": owner.windowTitle()[:60],
                "windowID": self.window_id(owner), "project": project, "projectID": project_id}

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
        elif self.targets:
            text = label("请在手机上选择共享终端。", "Select a shared terminal on the phone.")
        elif self.terminal is None and not self.await_first_pane:
            text = label("暂无共享终端。可调整共享范围，或允许手机新建终端。",
                         "No shared terminals. Adjust the scope or allow the phone to create a terminal.")
        else:
            text = label("可先连接手机，再在此窗格启动终端，或从手机新建终端。",
                         "Connect now. Start this pane later or create a terminal from your phone.")
        if self.target_label.text() != text:
            self.target_label.setText(text)

    def sync_watches(self):
        old_keys = set(self.watches)
        for key in old_keys - set(self.targets):
            self.unwatch(key)
        for key, (_, term, _) in self.targets.items():
            if key in self.watches:
                continue
            self.watches[key] = []
            self.seen_output[key] = getattr(term, "_output_revision", 0)
            for signal, kind in (("interaction_requested", "waiting"),
                                 ("attention_requested", "idle"), ("alert_matched", "alert")):
                source = getattr(term, signal, None)
                if source is not None:
                    def capture(*_, target=key, category=kind):
                        self.record_event(target, category)
                    self.watches[key].append(source.connect(capture))

        if old_keys != self.targets.keys():
            self.publish_state()

    def unwatch(self, key):
        for connection in self.watches.pop(key, []):
            self.disconnect(connection)
        self.seen_output.pop(key, None)
        self.followed.pop(key, None)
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
        self.share_presets.setEnabled(enabled)
        if not enabled:
            self.share_presets.setChecked(False)
            self.launch.setChecked(False)

    def codex_profiles_changed(self, enabled):
        self.codex_full.setVisible(enabled)
        if not enabled:
            self.codex_full.setChecked(False)
        self.refresh_if_active()

    def launch_changed(self, enabled):
        self.codex_profiles.setVisible(enabled)
        if not enabled:
            self.codex_profiles.setChecked(False)
        self.background_grants.clear()
        self.projects.clear()
        self.project_picker.setVisible(enabled)
        self.add_windows.setVisible(enabled)
        self.project_names.setVisible(enabled)
        self.remove_folder.setVisible(enabled)
        self.remove_folder.setEnabled(False)
        self.project_names.clear()
        if enabled and self.saved_projects is not None:
            for path in self.saved_projects:
                self.register_project(path)
        elif enabled and self.valid() and not getattr(self.terminal, "_ssh_recovery", None):
            cwd = (self.terminal.get_cwd() or getattr(self.terminal, "_working_dir", None)
                   if self.terminal is not None else None)
            if not cwd and self.primary not in self.targets:
                cwd = getattr(self.parent(), "_window_cwd", None)
            if cwd:
                self.add_project(cwd)
            if self.saved_projects is None:
                # Do not silently authorize another working directory on a later startup.
                self.saved_projects = []
        if not enabled and self.pending_launch:
            self.finish_launch(False)
        self.refresh_if_active()

    def window_list_changed(self, enabled):
        # A later re-enable must not revive an outstanding window grant.
        if not enabled:
            self.window_paths.clear()
            if self.pending_launch and self.pending_launch[-1] is not None:
                self.finish_launch(False)
        self.refresh_if_active()

    def open_windows(self, *, recheck=False):
        if not (self.multiple.isChecked() and self.window_list.isChecked()):
            return []
        panels = self.parent()._iter_navigators()
        if not panels:
            return []
        panel = panels[0]
        base = getattr(self.terminal, "_working_dir", None) or getattr(self.parent(), "_window_cwd", None)
        rows = []
        paths = {}
        for owner in panel._ordered_main_windows(QApplication.instance()):
            cwd = getattr(owner, "_window_cwd", None)
            if not cwd or (self.same_project.isChecked() and cwd != base):
                continue
            # Cache resolved paths between frames. Recheck aliases again
            # before granting or using a directory, including after a symlink changes.
            folder = None if recheck else self.window_paths.get(cwd)
            if folder is None:
                try:
                    folder = Path(cwd).resolve(strict=True)
                except (OSError, RuntimeError, ValueError):
                    folder = Path(cwd)
            paths[cwd] = folder
            alias = panel._folder_aliases.get(panel._folder_key(owner))
            rows.append((owner, folder, (alias or Path(cwd).name or folder.anchor)[:120]))
        self.window_paths = paths
        return rows

    def window_rows(self, allowed):
        grants = {path: key for key, path in self.projects.items()} if allowed and self.launch.isChecked() else {}
        return [{"id": self.window_id(owner), "name": name, "project": grants.get(folder, "")}
                for owner, folder, name in self.open_windows()]

    def authorize_open_folders(self):
        if not self.launch.isChecked():
            return
        folders = list(dict.fromkeys(path for _, path, _ in self.open_windows(recheck=True)
                                     if path not in self.projects.values()))
        if not folders:
            QMessageBox.information(self, self.add_windows.text(), label(
                "当前没有需要新增授权的窗口目录。",
                "No additional open folders need authorization."))
            return
        from PyQt6.QtWidgets import QDialogButtonBox
        prompt = QDialog(self)
        prompt.setWindowTitle(self.add_windows.text())
        layout = QVBoxLayout(prompt)
        warning = QLabel(label(
            "允许此手机在勾选的目录新建终端和启动 Codex。关闭窗口后授权仍有效，可在项目目录列表中移除。",
            "Allow this phone to start shells and Codex in checked folders. Access persists after closing a window until you remove the folder."))
        warning.setWordWrap(True)
        layout.addWidget(warning)
        choices = QListWidget()
        for path in folders:
            item = QListWidgetItem(str(path), choices)
            item.setToolTip(str(path))
            item.setCheckState(Qt.CheckState.Checked)
        layout.addWidget(choices)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(label("授权所选目录", "Authorize selected folders"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(prompt.accept)
        buttons.rejected.connect(prompt.reject)
        layout.addWidget(buttons)
        prompt.resize(540, 360)
        device = self.device_file
        accepted = prompt.exec()
        if sip.isdeleted(self) or sip.isdeleted(prompt):
            return
        prompt.deleteLater()
        if not accepted or not self.launch.isChecked() or self.device_file != device:
            return
        folders = [path for i, path in enumerate(folders) if choices.item(i).checkState() == Qt.CheckState.Checked]
        current = {path for _, path, _ in self.open_windows(recheck=True)}
        for path in folders:
            try:
                if path in current and path.resolve(strict=True) == path and path.is_dir() and path not in self.projects.values():
                    self.register_project(path)
            except (OSError, RuntimeError):
                continue
        self.saved_projects = list(self.projects.values())
        self.save_settings()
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
        self.register_project(path)
        self.saved_projects = list(self.projects.values())
        self.save_settings()

    def register_project(self, path):
        key = secrets.token_hex(12)
        self.projects[key] = path
        self.project_names.addItem(str(path), key)
        self.project_names.setItemData(self.project_names.count() - 1, str(path), Qt.ItemDataRole.ToolTipRole)
        self.project_names.setCurrentIndex(self.project_names.count() - 1)
        self.remove_folder.setEnabled(True)

    def remove_project(self):
        key = self.project_names.currentData()
        if key not in self.projects:
            return
        self.background_grants.clear()
        del self.projects[key]
        self.project_names.removeItem(self.project_names.currentIndex())
        self.remove_folder.setEnabled(bool(self.projects))
        self.saved_projects = list(self.projects.values())
        self.save_settings()
        if self.pending_launch:
            self.finish_launch(False)
        self.refresh_if_active()

    def read_background(self, callback, work=None):
        import threading
        import session_host
        result = []

        def fetch():
            try:
                result.append(work() if work else list(session_host.sessions("metrics")))
            except session_host.ERRORS:
                result.append(None)

        def ready():
            if sip.isdeleted(self):
                return
            if result:
                callback(result[0])
            elif worker.is_alive():
                QTimer.singleShot(80, ready)
            else:
                callback([])

        worker = threading.Thread(target=fetch, daemon=True)
        worker.start()
        QTimer.singleShot(80, ready)

    def refresh_background(self):
        if self._background_busy or self.background_check_pending or time.monotonic() < self.background_check_at:
            return
        self.background_check_pending = True
        from session_host import end_args
        grants = self.background_grants.copy()

        def update(rows):
            self.background_check_pending = False
            if rows is None or self._background_busy:
                return
            self.background_check_at = time.monotonic() + 5
            live = {s.get("lease"): s for s in rows if s.get("lease") and not s.get("ending")}
            for token, row in grants.items():
                if self.background_grants.get(token) is not row:
                    continue
                current = live.get(row["lease"])
                if not current or current["id"] != row["id"]:
                    del self.background_grants[token]
                elif (current["deadline"] != row["deadline"] or current.get("revision") != row.get("revision")
                      or ("end" in row["rights"] and end_args(current) != end_args(row))):
                    # Invalidate the phone's pending confirmation whenever the
                    # host's stop guard changes, including output from builtins.
                    self.set_background_grant(current, True, row["rights"])
                else:
                    now = time.monotonic()
                    if "cpu_time" in current and "sample" in row and now > row["sample"]:
                        current["cpu"] = max(0, current["cpu_time"] - row["cpu_time"]) * 100 / (now - row["sample"])
                    if "cpu_time" in current:
                        current["sample"] = now
                    self.background_grants[token] = dict(current, rights=row["rights"])

        self.read_background(update)

    def grant_background(self):
        socket, key = self.phone, self.selected
        if not self.modern or not self.permits_preview(socket, key):
            QMessageBox.information(self, "Stellar Terminal", label("请先连接并批准手机查看", "Connect and approve viewing first"))
            return
        self.background_button.setEnabled(False)
        self.read_background(lambda rows: self.background_menu(socket, key, rows))

    def background_menu(self, socket, key, rows):
        from session_ui import label as session_label
        self.background_button.setEnabled(True)
        if not self.isVisible() or not self.permits_preview(socket, key):
            return
        menu = QMenu(self)
        menu.addAction(label("选择终端设置权限，仅本次连接有效", "Choose permissions per terminal for this connection")).setEnabled(False)
        revoke = menu.addAction(label("撤销全部后台权限", "Revoke all background access"))
        choices = {}
        for row in rows or []:
            if not row.get("lease") or row.get("ending") or row.get("attached"):
                continue
            granted = any(g["lease"] == row["lease"] for g in self.background_grants.values())
            action = menu.addAction(("✓ " if granted else "") + session_label(row).replace("&", "&&") + "…")
            choices[action] = row
        if not choices:
            menu.addAction(label("没有可用的后台终端", "No detached terminals")).setEnabled(False)
        chosen = menu.exec(self.background_button.mapToGlobal(self.background_button.rect().bottomLeft()))
        menu.deleteLater()
        if socket is not self.phone or not self.permits_preview(socket, key):
            return
        if chosen == revoke:
            self.background_grants.clear()
        elif chosen in choices:
            row = choices[chosen]
            rights = self.choose_background_rights(row)
            if rights is not None and self.permits_preview(socket, key):
                self.set_background_grant(row, bool(rights), rights)
        self.refresh_if_active()

    def choose_background_rights(self, row):
        from PyQt6.QtWidgets import QDialogButtonBox
        from session_ui import label as session_label
        dialog = QDialog(self)
        dialog.setWindowTitle(session_label(row))
        layout = QVBoxLayout(dialog)
        current = next((g["rights"] for g in self.background_grants.values()
                        if g["lease"] == row["lease"]), {"preview"})
        options = {"preview": label("只读预览", "Read-only preview"),
                   "extend": label("续时 2 小时", "Extend by 2 hours"),
                   "attach": label("接管并操作终端", "Attach and control the terminal"),
                   "end": label("结束终端及其进程", "Stop terminal and its processes")}
        manage = self.permits_launch(self.phone, self.selected) and Path(row["cwd"]) in self.projects.values()
        if not manage:
            layout.addWidget(QLabel(label("仅授权查看此终端，不允许输入或新建。", "Preview only. No input or launch permission.")))
        checks = {}
        for kind, text in options.items():
            check = QCheckBox(text)
            check.setEnabled(kind == "preview" or (manage and (kind != "extend" or bool(row["deadline"]))))
            check.setChecked(check.isEnabled() and kind in current)
            checks[kind] = check
            layout.addWidget(check)
        layout.addWidget(QLabel(label("接管后可输入命令，包括退出命令。", "After attaching, commands including exit can be sent.")))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.addButton(label("撤销", "Revoke"), QDialogButtonBox.ButtonRole.DestructiveRole).clicked.connect(lambda: dialog.done(2))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        result = dialog.exec()
        rights = {kind for kind, check in checks.items() if check.isChecked()}
        dialog.deleteLater()
        return rights if result == 1 else set() if result == 2 else None

    def set_background_grant(self, info, enabled, rights=("preview",)):
        for token, row in list(self.background_grants.items()):
            if row["id"] == info["id"]:
                del self.background_grants[token]
        allowed = frozenset(rights).intersection({"attach", "preview", "extend", "end"})
        if not info["deadline"]:
            allowed = allowed.difference({"extend"})
        if not self.permits_launch(self.phone, self.selected) or Path(info["cwd"]) not in self.projects.values():
            allowed = allowed.intersection({"preview"})
        if enabled and allowed and info.get("lease"):
            if "cpu_time" in info:
                info = dict(info, sample=time.monotonic())
            token = ("timed-" if info["deadline"] else "manual-") + secrets.token_hex(16)
            self.background_grants[token] = dict(info, rights=allowed)

    def background_action(self, socket, message):
        import session_host
        key, kind, token = (message.get(k) for k in ("target", "launch", "project"))
        row = self.background_grants.get(token) if isinstance(token, str) else None
        def authorized():
            return (token in self.background_grants and kind in row["rights"] and self.modern and not self.pending_launch
                    and not self.image_job and self.permits_preview(socket, key)
                    and (kind == "preview" or (self.permits_launch(socket, key)
                                               and Path(row["cwd"]) in self.projects.values())))

        if (not row or not authorized() or self._background_busy
                or set(message) != {"launch", "target", "project"}):
            socket.sendTextMessage('{"accepted":false}')
            return
        self._background_busy = True
        folder = Path(row["cwd"])

        def check():
            if folder.resolve(strict=True) != folder or not folder.is_dir():
                return None
            return session_host.request(row["id"], "status", lease=row["lease"])

        def perform():
            args = dict(lease=row["lease"])
            if kind == "extend" and row["deadline"]:
                return session_host.request(row["id"], "renew", ttl=7200, extend=True,
                                            expected=row["deadline"], **args)
            if kind == "end":
                return session_host.request(row["id"], kind, **session_host.end_args(row))
            if kind == "preview":
                return session_host.request(row["id"], kind, **args)

        def finish(result):
            self._background_busy = False
            if socket is not self.phone or socket not in self.clients:
                return
            if not result or not authorized():
                self.background_grants.pop(token, None)
                socket.sendTextMessage(json.dumps({"accepted": False, "reason": "后台终端已变化，请重新授权"}))
            else:
                reply = {"accepted": True, "backgroundResult": kind}
                if kind == "preview":
                    reply.update(project=token, preview="\n".join(result["lines"]).rstrip()[-16384:])
                elif kind == "extend":
                    if "jobs" in row:
                        result["jobs"] = row["jobs"]
                    self.set_background_grant(result, True, row["rights"])
                elif kind == "end":
                    del self.background_grants[token]
                self.note_action()
                self.record_share(label("手机管理后台终端", "Phone managed background terminal") + " · " + kind)
                socket.sendTextMessage(json.dumps(reply))
            self.refresh_if_active()

        def dispatch(live):
            if (not live or not authorized() or live.get("lease") != row["lease"]
                    or live["attached"] or live["ending"] or live["cwd"] != row["cwd"]
                    or (kind in ("extend", "end") and live["deadline"] != row["deadline"])):
                finish(None)
            elif kind == "attach":
                self._background_busy = False
                del self.background_grants[token]
                try:
                    self.open_phone_tab(socket, key, folder, row["title"], [], row)
                except (RuntimeError, *session_host.ERRORS):
                    finish(None)
            else:
                self.read_background(finish, perform)
        self.read_background(dispatch, check)

    def codex_options(self):
        options = {}
        if not self.launch.isChecked() or not self.codex_profiles.isChecked():
            return options
        for preset in getattr(self.parent(), "presets", ()):
            parsed = codex_profile(preset)
            if not parsed:
                continue
            env, flags = parsed
            if flags and not self.codex_full.isChecked():
                continue
            token = hashlib.blake2s(json.dumps(parsed, sort_keys=True).encode(),
                                    key=self.project_group_key, digest_size=16).hexdigest()
            port = env["http_proxy"].rstrip("/").split(":")[-1] if env else ""
            options[token] = (dict(id=token, port=port, full=bool(flags)), env, flags)
            if len(options) == 32:
                break
        return options

    def start_tab(self, socket, message):
        from dialogs import get_terminal_shell
        from local_ai_cli import executable, interactive_command
        key, kind, project = (message.get(k) for k in ("target", "launch", "project"))
        if (not self.modern or not self.permits_launch(socket, key)
                or not isinstance(project, str) or project not in self.projects
                or set(message) - {"launch", "target", "project", "window", "codexProfile", "confirmFull"}
                or ("confirmFull" in message and "codexProfile" not in message)
                or ("codexProfile" in message and (kind != "codex" or not isinstance(message["codexProfile"], str)))
                or kind not in ("shell", "codex")
                or self.pending_launch or self.image_job):
            socket.sendTextMessage('{"accepted":false}')
            return
        folder = self.projects[project]
        owner = None
        if "window" in message:
            owner = next((w for w, path, _ in self.open_windows(recheck=True)
                          if self.window_id(w) == message["window"] and path == folder), None)
            if owner is None:
                socket.sendTextMessage(json.dumps({"accepted": False, "reason": "窗口已关闭、目录或权限已变化，请重新选择"}))
                return
        try:
            if folder.resolve(strict=True) != folder or not folder.is_dir():
                raise OSError()
        except (OSError, RuntimeError):
            socket.sendTextMessage(json.dumps({"accepted": False, "reason": "项目目录已变化，请在电脑重新授权"}))
            return
        if kind == "shell":
            command = [get_terminal_shell()]
        else:
            binary = executable("codex")
            if not binary:
                socket.sendTextMessage(json.dumps({"accepted": False, "reason": "电脑未找到 Codex CLI"}))
                return
            try:
                command = interactive_command(binary)
            except FileNotFoundError:
                socket.sendTextMessage(json.dumps({"accepted": False, "reason": "电脑已找到 Codex，但找不到所需的 Node.js，请检查安装和 PATH"}))
                return
            if sys.platform == "win32" and binary.lower().endswith((".cmd", ".bat")):
                command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", binary]
            if "codexProfile" in message:
                option = self.codex_options().get(message["codexProfile"])
                if not option or message.get("confirmFull", False) is not option[0]["full"]:
                    socket.sendTextMessage(json.dumps({"accepted": False, "reason": "Codex 预设或授权已变化，请重新选择并确认"}))
                    return
                _, env, flags = option
                if env:
                    command = ["/usr/bin/env", *(f"{k}={v}" for k, v in env.items()), *command]
                command.extend(flags)
        name = (folder.name or str(folder)) + (" · Codex" if kind == "codex" else " · Shell")
        self.open_phone_tab(socket, key, folder, name, command, window=owner,
                            profile=message.get("codexProfile", "") if kind == "codex" else None)

    def open_phone_tab(self, socket, key, folder, name, command, row=None, *, window=None, profile=None):
        owner = window if window is not None else self.parent()
        previous = owner.tab_widget.currentWidget()
        focused = owner.active_terminal
        index = owner._add_new_tab(tab_name=name, tab_cwd=str(folder))
        term = owner.tab_terminals[index][0]
        term._phone_created = True
        term._phone_codex_profile = profile
        if row:
            term.set_working_dir(str(folder))
            term.start_process([], cwd=str(folder), managed=dict(sid=row["id"], lease=row["lease"]))
        else:
            term.start_process(command, cwd=str(folder))
        if previous is not None and owner.tab_widget.indexOf(previous) >= 0:
            owner.tab_widget.setCurrentWidget(previous)
            if focused is not None and owner._owns_terminal(focused):
                owner.active_terminal = focused
                focused.setFocus()
        self.pending_launch = (socket, key, term, time.monotonic() + 10, owner, folder if window is not None else None)
        self.check_launch()

    def check_launch(self):
        if not self.pending_launch:
            return
        socket, key, term, limit, owner, folder = self.pending_launch
        if (not self.permits_launch(socket, key) or sip.isdeleted(term)
                or sip.isdeleted(owner) or not owner._owns_terminal(term) or time.monotonic() > limit):
            self.finish_launch(False)
            return
        starting = term.is_starting()
        if folder is not None and (folder not in self.projects.values() or not any(
                w is owner and path == folder for w, path, _ in self.open_windows(recheck=not starting))):
            self.finish_launch(False)
        elif starting:
            self.launch_timer.start(80)
        else:
            self.finish_launch(term.is_running())

    def finish_launch(self, ok):
        self.launch_timer.stop()
        socket, _, term, _, owner, _ = self.pending_launch
        self.pending_launch = None
        if socket is not self.phone or socket not in self.clients:
            return
        if ok:
            self.note_action()
            if getattr(term._backend, "existing", False):
                self.record_share(label("手机接管后台终端", "Background terminal attached from phone"))
            else:
                self.record_share(label("手机新建终端", "Terminal created from phone"))
            self.selected = secrets.token_hex(12)
            if not self.targets and owner is self.parent():
                self.terminal = term
                self.primary = self.selected
            self.targets[self.selected] = (owner, term, term._backend)
            self.sync_watches()
            self.refresh_if_active()
            reply = {"accepted": True, "created": self.selected}
            if getattr(term, "_phone_codex_profile", None) is not None:
                reply["codexProfile"] = term._phone_codex_profile
            if getattr(term._backend, "existing", False):
                reply["backgroundResult"] = "attach"
            socket.sendTextMessage(json.dumps(reply))
        else:
            socket.sendTextMessage(json.dumps({"accepted": False, "reason": "未接入新终端，请检查电脑端状态"}))

    def follow_changed(self):
        enabled = self.follow.isChecked()
        self.follow_ssh.setEnabled(enabled)
        if not enabled:
            self.follow_ssh.setChecked(False)
        if not (self.approved or self.persistent):
            return
        self.control.setChecked(False)
        for key, ssh in list(self.followed.items()):
            if not enabled or (ssh and not self.follow_ssh.isChecked()):
                self.remove_target(key)
        self.refresh_if_active()

    def add_started_pane(self, owner, term, ssh):
        if not self.follow.isChecked() or (ssh and not self.follow_ssh.isChecked()):
            return
        self.prune()
        self.attach_started_terminal()
        if any(target[1] is term for target in self.targets.values()):
            return
        candidate = (owner, term, term._backend)
        if not self.target_valid(candidate):
            return
        key = secrets.token_hex(12)
        self.followed[key] = ssh
        self.targets[key] = candidate
        self.sync_watches()
        self.refresh_if_active()

    def change_scope(self, enabled):
        if not self.valid():
            self.reject()
            return
        self.control.setChecked(False)
        self.rebuild_scope(enabled)

    def rebuild_scope(self, enabled):
        # Resolve the first pane before enumerating the remaining panes.
        self.prune()
        self.attach_started_terminal()
        self.selected = self.primary
        previous = self.targets
        self.targets = {k: v for k, v in previous.items() if k == self.primary}
        if enabled:
            base = getattr(self.terminal, "_working_dir", None) if self.primary in self.targets else None
            for owner in QApplication.topLevelWidgets():
                if not isinstance(owner, type(self.parent())):
                    continue
                for panes in getattr(owner, "tab_terminals", {}).values():
                    for term in panes:
                        if term is self.terminal or sip.isdeleted(term):
                            continue
                        if self.same_project.isChecked() and (not base or getattr(term, "_working_dir", None) != base):
                            continue
                        candidate = (owner, term, term._backend)
                        if self.target_valid(candidate):
                            self.targets[secrets.token_hex(12)] = candidate
        retained = {t[1] for t in self.targets.values()}
        for _, term, _ in previous.values():
            if term not in retained:
                self.release_turn(term)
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

    def remove_target(self, key):
        self.release_turn(self.targets[key][1])
        self.unwatch(key)
        del self.targets[key]
        if key == self.primary:
            self.primary = secrets.token_hex(12)
            self.terminal = None
            self.await_first_pane = False
        if self.selected == key:
            self.selected = secrets.token_hex(12)
            self.cancel_image()
            if self.pending_launch:
                self.finish_launch(False)
            self.update_label()
        self.publish_state()

    def prune(self):
        for key, target in list(self.targets.items()):
            if not self.target_valid(target):
                self.remove_target(key)
        if self.terminal is not None and (sip.isdeleted(self.terminal)
                or not self.parent()._owns_terminal(self.terminal)
                or self.terminal._cleaned_up):
            self.terminal = None
            self.await_first_pane = False

    def move_to_window(self, owner):
        previous = self.parent()
        visible = self.isVisible()
        previous.destroyed.disconnect(self.stop)
        if self.expiry_prompt is not None:
            previous.statusBar().removeWidget(self.expiry_prompt)
            owner.statusBar().addPermanentWidget(self.expiry_prompt)
            self.expiry_prompt.show()
        self.setParent(owner, self.windowFlags())
        owner.destroyed.connect(self.stop)
        self.await_first_pane = False
        if self.pending_launch:
            self.finish_launch(False)
        if visible:
            self.show()
        self.refresh()
        update_phone_buttons()

    def record_share(self, action):
        name = self.phone_name().replace("\n", " ")[:40]
        _share_history.appendleft(f"{dt.datetime.now():%H:%M:%S}  ·  {name}  ·  {action}")

    def log_permissions(self):
        if self.persistent or self.approved or self.settings_hash:
            option = self.sender()
            prefix = label("开启", "Enabled") if option.isChecked() else label("关闭", "Disabled")
            self.record_share(prefix + " · " + option.text())

    def update_startup_note(self):
        automatic = self.autostart.isChecked()
        active = self.persistent or self.approved
        self.once.setVisible(automatic and active)
        self.disable_and_stop.setVisible(automatic and active)
        self.startup_note.setVisible(bool(self.settings_hash) and not self.save_attempts)
        if automatic:
            timing = self.duration.currentText()
            if self.duration.currentData():
                timing = label("重新计时 ", "New timer ") + timing
            self.startup_note.setText(label("下次启动自动共享", "Next launch shares automatically")
                                      + " · " + self.permission_text(saved=True) + " · " + timing)
        else:
            self.startup_note.setText(label("仅本次共享，下次启动需手动开启。",
                                            "This time only. Start sharing manually next time."))

    def stop_and_disable(self):
        self.autostart.setChecked(False)
        failure = self.save_error if self.save_attempts else ""
        owner = self.parent()
        self.reject()
        if failure:
            # Closing cancels the retry timer. Keep the warning visible on the host.
            owner.statusBar().showMessage(label("已停止共享。", "Sharing stopped. ")
                                          + failure, 12000)

    def change_duration(self):
        if self.expire_if_due():
            return
        if self.persistent or self.approved:
            self.begin_duration()
        self.update_startup_note()
        self.save_settings()

    def begin_duration(self):
        seconds = self.duration.currentData() * 60
        self.expires_at = time.time() + seconds if seconds else None
        self.monotonic_end = time.monotonic() + seconds if seconds else None
        self.update_deadline()
        self.record_share(label("共享时长", "Sharing duration") + " · " + self.duration.currentText())
        self.publish_state()

    def remaining_seconds(self):
        return min(self.expires_at - time.time(), self.monotonic_end - time.monotonic())

    def update_expiry_prompt(self):
        if self.expires_at is None or not 0 < self.remaining_seconds() <= 300:
            if self.expiry_prompt is not None:
                self.expiry_prompt.hide()
                self.expiry_prompt.deleteLater()
                self.expiry_prompt = None
            return
        if self.expiry_prompt is None:
            bar = self.parent().statusBar()
            self.expiry_prompt = QWidget()
            row = QHBoxLayout(self.expiry_prompt)
            row.setContentsMargins(0, 0, 0, 0)
            self.expiry_notice = QLabel()
            self.expiry_notice.setTextFormat(Qt.TextFormat.PlainText)
            row.addWidget(self.expiry_notice)
            for minutes, source in zip((15, 60), self.extensions):
                button = QPushButton(source.text())
                button.setAccessibleName(self.phone_name() + " " + source.text())
                button.clicked.connect(lambda _, value=minutes: self.extend_duration(value))
                row.addWidget(button)
            bar.addPermanentWidget(self.expiry_prompt)
            self.destroyed.connect(self.expiry_prompt.deleteLater)
            self.expiry_prompt.show()
        seconds = max(0, int(self.remaining_seconds()))
        self.expiry_notice.setText(self.phone_name() + label(" 共享即将到期 ", " sharing ends in ")
                                   + f"{seconds // 60}:{seconds % 60:02d}")

    def update_deadline(self):
        self.update_expiry_prompt()
        for button in self.extensions:
            button.setVisible(self.expires_at is not None)
        until = dt.datetime.fromtimestamp(self.expires_at).strftime("%m-%d %H:%M:%S") if self.expires_at else ""
        self.expiry_label.setText(label("自动停止于 ", "Stops at ") + until if until else "")

    def extend_duration(self, minutes):
        if self.expires_at is None or self.expire_if_due():
            return
        self.expires_at += minutes * 60
        self.monotonic_end += minutes * 60
        self.update_deadline()
        self.record_share(label(f"本次延长 {minutes} 分钟", f"Extended by {minutes} minutes"))
        self.publish_state()
        self.refresh_if_active()

    def expired(self):
        return self.expires_at is not None and (time.time() >= self.expires_at or time.monotonic() >= self.monotonic_end)

    def expire_if_due(self):
        if not self.expired():
            return False
        message = label("共享已到期", "Sharing expired")
        self.end_reason = "expired"
        self.record_share(message)
        self.parent().statusBar().showMessage(self.phone_name() + " · " + message, 6000)
        self.reject()
        return True

    def log_connection(self, event):
        if self.connection_id:
            stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            _connection_events.appendleft(f"{stamp}  {self.connection_id}  {event}")
            if event != "connected":
                self.connection_id = None

    def notify_connection(self, connected):
        message = label("手机已连接", "Phone connected") if connected else label("手机已断开", "Phone disconnected")
        if self.connection_id:
            message += " · " + self.connection_id
            self.log_connection("connected" if connected else "disconnected")
        self.record_share(message)
        self.parent().statusBar().showMessage(message + " · " + self.phone_name(), 3500)

    def connection_state(self):
        if self.approved:
            return "connected"
        if self.persistent:
            return "waiting" if self.server.isListening() else "offline"
        return "inactive"

    def state_label(self):
        return {
            "connected": label("已连接", "Connected"),
            "waiting": label("等待连接", "Waiting for phone"),
            "offline": label("网络异常，正在重试", "Offline · Retrying"),
            "inactive": label("未共享", "Not sharing"),
        }[self.connection_state()]

    def phone_name(self):
        return self.nickname.text().strip() or str(self.server.serverPort() or self.primary[:4])

    def toggle_read_only(self):
        if not (self.approved or self.persistent) or self.expire_if_due():
            return
        self.temporary_read_only = not self.temporary_read_only
        if self.temporary_read_only:
            self.cancel_image()
            if self.pending_launch:
                self.finish_launch(False)
        self.record_share(self.read_only_action(not self.temporary_read_only))
        self.publish_state()
        self.refresh_if_active()

    @staticmethod
    def read_only_action(active):
        return (label("取消临时只读", "End temporary read-only") if active else
                label("临时只读", "Make temporarily read-only"))

    def permission_text(self, *, saved=False):
        if not saved and controls_paused():
            permissions = [label("所有手机控制已暂停 · 只读", "All phone control paused · Read only")]
        elif not saved and self.temporary_read_only:
            permissions = [label("临时只读 · 已保留原权限", "Temporarily read-only · Permissions preserved")]
        else:
            permissions = [label("可执行命令", "Commands allowed") if self.control.isChecked()
                           else label("只读", "Read only")]
            if self.launch.isChecked():
                permissions.append(label("可新建终端", "Can launch terminals"))
                if self.codex_full.isChecked():
                    permissions.append(label("Codex 完全访问", "Codex full access"))
            if self.share_presets.isChecked() and self.control.isChecked():
                permissions.append(label("快捷命令", "Presets"))
        if self.multiple.isChecked():
            if self.window_list.isChecked():
                permissions.append(label("窗口列表", "Window list"))
            permissions.append(label("同启动目录", "Same start folder") if self.same_project.isChecked()
                               else label("所有共享窗格", "All shared panes"))
        else:
            permissions.append(label("当前窗格", "Current pane"))
        if self.follow.isChecked():
            permissions.append(label("新增终端含 SSH", "New panes incl. SSH") if self.follow_ssh.isChecked()
                               else label("新增本地终端", "New local panes"))
        if self.scrollback.isChecked():
            permissions.append(label("含回滚历史", "Scrollback"))
        return " · ".join(permissions)

    def summary(self):
        port = self.server.serverPort() or getattr(self, "saved_port", "")
        address = endpoint_label(self.host.currentText(), port) if port else self.host.currentText()
        count = len(self.targets)
        panes = label(f"{count} 个窗格", f"{count} pane" if count == 1 else f"{count} panes")
        details = [address, panes]
        if self.expires_at is not None:
            details.append(self.expiry_label.text())
        if self.approved and self.latency_ms is not None:
            details.append(f"{self.latency_ms} ms")
        return " · ".join([self.phone_name(), self.state_label(), self.permission_text()]) + "\n    " + " · ".join(details)

    def publish_state(self):
        self.permission_note.setText(self.permission_text())
        self.update_startup_note()
        if self.persistent or self.approved:
            self.close_button.setText(label("停止共享", "Stop sharing"))
        update_phone_buttons()

    @property
    def sharing_badge(self):
        return getattr(self.parent(), "_phone_share_status", None)

    def hide_sharing(self):
        if self.approved or self.persistent:
            self.hide()
            self.publish_state()

    def remember_selection(self):
        # Viewing a phone must never change which device can resume sharing.
        if self.device_file.is_file():
            try:
                save_device(self.device_file.with_name("last-viewed.json"), {"file": self.device_file.name})
            except OSError:
                logger.warning("Could not remember selected phone")

    def restore_window(self):
        self.remember_selection()
        self.update_overview()
        self.show()
        self.raise_()
        self.activateWindow()

    def forget(self):
        if self._unmanaged_routes or self.relay_routes or (self._relay and self.relay_page.busy):
            warning = label("撤销后会在 SSH 可用时清理新版中继。旧版需手动清理。确认撤销？",
                            "New listeners will be removed when SSH is available. Remove legacy ones manually. Revoke?")
            if self._unmanaged_routes:
                warning = label("中继管理不可用，撤销配对后需手动清理中继。确认撤销？",
                                "Relay management is unavailable. Remove listeners manually after revocation. Revoke?")
            if QMessageBox.question(self, self.revoke.text(), warning,
                                    defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        expected = self.settings_hash
        record = {}
        try:
            if expected and self.device_file.exists():
                record = json.loads(self.device_file.read_text())
                if record["hash"] != expected:
                    raise ValueError("Pairing changed")
            routes = self.saved_routes(record)
            saved_count = len(routes)
            if self._maintenance and record:
                for pending in self._maintenance.installing_routes(self.device_file, record):
                    if not any(all(r.get(k) == pending[k] for k in ("ssh", "desktop", "phone", "version")) for r in routes):
                        routes.append(pending)
            manual = []
            if routes:
                manual = self._maintenance.queue_retirement(self.device_file, routes, record)
            queued = len(routes) - len(manual)
            raw_routes = record.get("relayRoutes")
            if raw_routes and (not isinstance(raw_routes, list) or len(raw_routes) > saved_count):
                manual.append(f"TCP {record.get('port', '—')}")
            self.device_file.unlink(missing_ok=True)
            self.end_reason = "revoked"
            self.stop()
            notices = []
            if manual:
                notices.append(label("请手动检查中继", "Review relays manually") + " · " + ", ".join(manual))
            if queued:
                notices.append(label("中继清理已排队，可在手机共享管理中查看进度",
                                     "Relay cleanup queued. Check Phone sharing controls for progress."))
                self._maintenance.start_cleanup(self.device_file.parent)
            try:
                mobile_keys.forget(record)
            except mobile_keys.StorageError:
                notices.append(label("系统凭据未删除", "System credential could not be removed"))
            for notice in notices:
                self.record_share(notice)
            if notices and hasattr(self.parent(), "statusBar"):
                self.parent().statusBar().showMessage(" · ".join(notices), 15000)
            mark_review(self.device_file, False)
            self.record_share(label("撤销配对", "Pairing revoked"))
            update_phone_buttons()
        except (OSError, ValueError, KeyError, TypeError):
            self.stop()
            mark_review(self.device_file, True)
            self.revoke.setEnabled(False)
            self.status.setText(label("已停止共享，移除失败。请重新打开窗口核对配对。", "Sharing stopped. Reopen to check the pairing."))
            return
        self.reject()

    def remember_device(self):
        self.remember_selection()
        try:
            save_device(self.device_file.with_name("last-device.json"), {"file": self.device_file.name})
        except OSError:
            logger.warning("Could not remember last shared phone")

    def lock_blocks_sharing(self, resume):
        monitor = lock_monitor()
        monitor.begin()
        if monitor.pending:
            self.status.setText(label("正在检查锁屏状态…", "Checking lock state…"))
            if not getattr(self, "_checking_lock", False):
                self._checking_lock = True

                def checked():
                    if not sip.isdeleted(self) and self._checking_lock:
                        self._checking_lock = False
                        resume()

                monitor.ready.connect(checked, Qt.ConnectionType.SingleShotConnection)
            return True
        if lock_stops_sharing():
            self.status.setText(label("锁屏策略已阻止共享，请解锁并检查系统状态。",
                                      "Lock policy blocked sharing. Unlock and check session status."))
            return True
        return False

    def open_saved(self, *, startup=False):
        if self.lock_blocks_sharing(lambda: self.open_saved(startup=startup)):
            return
        if requires_review(self.device_file):
            return
        if not self.valid():
            self.reject()
            return
        try:
            record = json.loads(self.device_file.read_text())
            port = record["port"]
            if type(port) is not int or not 1 <= port <= 65535 or not isinstance(record["host"], str):
                raise ValueError("Invalid saved endpoint")
            available = list(dict.fromkeys(addresses()))
            host = matching_address(record["host"], available, self.preferred_host)
            if self.selected_host in available and network_kind(self.selected_host) == network_kind(record["host"]):
                host = self.selected_host
            if not host and not startup:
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
            if startup and record.get("autostart") is not True:
                self.reject()
                return
            legacy = "keyRef" not in record
            identity = record if legacy else dict(record, key=mobile_keys.unlock(record))
            configure_tls(self.server, host or record["host"], identity)
            listening = host and self.server.listen(QHostAddress(host), port)
            if not listening and not startup:
                raise OSError("Port unavailable")
            host = host or record["host"]
            # Persist the opaque project identifiers per pairing, never the paths.
            salt = record.get("project_salt")
            if isinstance(salt, str) and len(salt) == 32:
                self.project_group_key = bytes.fromhex(salt)
            if legacy or host != record["host"] or not salt:
                updated = dict(record, host=host, project_salt=self.project_group_key.hex())

                def save_current(path, data):
                    # A credential-store prompt can outlive changes in another window.
                    if json.loads(path.read_text()) != record:
                        raise ValueError("Pairing changed")
                    save_device(path, data)

                if legacy:
                    mobile_keys.save(self.device_file, updated, save_current)
                else:
                    save_current(self.device_file, updated)
            elif json.loads(self.device_file.read_text()) != record:
                raise ValueError("Pairing changed")
            self.device_hash = digest
        except mobile_keys.StorageError:
            self.server.close()
            self.status.setText(label("无法读取或保护配对密钥。请解锁系统凭据库后重试，或使用临时配对。",
                                      "Cannot access the pairing key. Unlock the system credential store and retry, or pair temporarily."))
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            self.server.close()
            self.status.setText(label("请检查原网络和端口，或撤销设备后重新配对。", "Check the original address and port or revoke and pair again."))
            return
        # Refresh the list at share time, using the restored or edited permissions.
        self.rebuild_scope(self.multiple.isChecked())
        self.saved_port = port
        self.persistent = True
        self.begin_duration()
        if not startup:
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
        if self.server.isListening():
            self.advertise()
            self.wait_for_phone()
        else:
            self.network_timer.start(8000)
            self.status.setText(label("正在等待网络或端口恢复…", "Waiting for network or port…"))
            self.publish_state()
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
        if self.expire_if_due():
            return
        if not self.persistent or not self.valid():
            return
        if self.server.isListening() and self._relay and self._relay.overlay(self.host.currentText()):
            self.reload_routes()
            self.maintain_routes()
        if self.phone is not None:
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
            self.publish_state()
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
            self.publish_state()
            return
        if self.host.findText(host) < 0:
            self.host.addItem(host)
        self.host.setCurrentText(host)
        self.update_device_label()
        self.advertise()
        self.wait_for_phone()

    def saved_routes(self, record):
        routes = record.get("relayRoutes")
        if not self._relay or not isinstance(routes, list):
            return []
        return [r for r in routes[:self._relay.MAX_RELAYS] if isinstance(r, dict)
                and all(self._relay.overlay(r.get(k)) for k in ("host", "phone", "desktop"))
                and isinstance(r.get("alias"), str)]

    def reload_routes(self):
        # Another manager can atomically replace the pairing while a socket is live.
        # Only import routes for this listener. Never reload permissions in place.
        try:
            record = json.loads(self.device_file.read_text())
        except (OSError, ValueError):
            return
        if (not isinstance(record, dict) or not self.settings_hash or record.get("hash") != self.settings_hash
                or record.get("port") != self.server.serverPort() or record.get("host") != self.host.currentText()
                or not isinstance(record.get("relayRoutes"), list)):
            return
        routes = self.saved_routes(record)
        if routes != self.relay_routes:
            self.apply_routes(routes)

    def maintain_routes(self):
        if time.monotonic() >= self.next_maintenance and self.persistent and self._relay and self._relay.overlay(self.host.currentText()):
            interval = 30 if len(self.relay_routes) > 1 else 60
            self.next_maintenance = time.monotonic() + (interval if self.approved else 240)
            self._maintenance.maintain(self, paired_files())

    def set_relay_routes(self, routes, opt_out=None, ssh_key=None):
        record = json.loads(self.device_file.read_text())
        if not self.settings_hash or record.get("hash") != self.settings_hash:
            raise ValueError("Pairing changed")
        record["relayRoutes"] = routes
        if opt_out is not None and ssh_key:
            blocked = set(record.get("excludedRelayHosts", []))
            if opt_out:
                blocked.add(ssh_key)
            else:
                blocked.discard(ssh_key)
            record["excludedRelayHosts"] = sorted(blocked)
        save_device(self.device_file, record)
        self.apply_routes(routes)

    def apply_routes(self, routes):
        self.relay_routes = routes
        self.relay_page.update_routes()
        if self.approved:
            self.reset_route()
            self.update_route_status()
            self.refresh()

    def relay_hosts(self):
        return [r["host"] for r in self.relay_routes
                if r.get("enabled") is True and r["desktop"] == self.host.currentText()]

    def reset_route(self):
        self.transport = ""
        self.next_path_sample = 0
        process, self.route_process = self.route_process, None
        if process is not None:
            # kill() is asynchronous. Let the probe outlive the closing dialog
            # until its finished/error signal schedules deletion.
            process.setParent(QApplication.instance())
            process.kill()
        self.route_button.hide()
        self.route_button.setEnabled(True)
        self.route_result.hide()
        self.route_status.hide()

    def update_route_status(self):
        if not self.approved or self.phone is None or not self._relay or not self._relay.overlay(self.host.currentText()):
            self.route_status.hide()
            return
        peer = self.phone.peerAddress().toString()
        hosts = self.relay_hosts()
        if peer in hosts:
            text = label("正在使用 Stellar Relay", "Using Stellar Relay") + " · " + peer
        elif hosts:
            text = label("当前使用电脑原地址，可在手机「连接诊断」中测速。",
                         "Using the desktop address. Compare routes in phone diagnostics.")
        else:
            text = label("当前端口没有启用 Stellar Relay，请在「中继」中配置。",
                         "No Stellar Relay enabled for this port. Set one up in Relays.")
        if self.transport and peer not in hosts:
            text = self.transport + " · " + text
        if self.latency_ms is not None:
            text = f"{self.latency_ms} ms · {text}"
        self.route_status.setText(text)
        self.route_status.show()
        self.route_button.setVisible(bool(self.tailscale_peer()))

    def tailscale_peer(self):
        if not self.approved or self.phone is None or network_kind(self.host.currentText()) != "tailscale":
            return None
        peer = self.phone.peerAddress().toString()
        return peer if self._relay and self._relay.overlay(peer) and peer not in self.relay_hosts() else None

    def try_direct(self, *, sample=False):
        # Ask the installed client to negotiate a path to this authenticated
        # peer only. Keep the pinned WebSocket and its permissions intact.
        peer = self.tailscale_peer()
        if not peer or self.route_process is not None:
            return
        self.next_path_sample = time.monotonic() + 90
        if not sample:
            self.route_result.show()
        binary = tailscale_binary()
        if not binary:
            if sample:
                return
            self.route_result.setText(label("找不到 Tailscale 命令行工具。", "Tailscale CLI not found."))
            return
        self.route_button.setEnabled(False)
        if not sample:
            self.route_result.setText(label("正在尝试直连…", "Trying a direct connection…"))
        process = self.route_process = QProcess(self)

        def finish(*_):
            if sip.isdeleted(process):
                return
            process.deleteLater()
            if sip.isdeleted(self) or self.route_process is not process:
                return
            self.route_process = None
            self.route_button.setEnabled(True)
            output = bytes(process.readAllStandardOutput()).decode(errors="replace")
            self.transport = transport_path(output)
            self.update_route_status()
            if sample:
                self.route_result.hide()
                return
            route = ping_route(output)
            if route == "direct":
                result = label("本次检测为 Tailscale 直连。", "Tailscale reported a direct connection.")
            elif route == "relay":
                result = label("Tailscale 未能直连手机，仍通过 Tailscale 中继。",
                               "Tailscale still uses a relay to reach the phone.")
            else:
                result = label("未能确认路径，请检查两端 Tailscale 状态。", "Path unknown. Check Tailscale on both devices.")
            self.route_result.setText(result)

        process.finished.connect(finish)
        process.errorOccurred.connect(finish)
        timeout = QTimer(process, interval=20000, singleShot=True)
        timeout.timeout.connect(process.kill)
        timeout.start()
        process.start(binary, ["ping", "--c=1" if sample else "--c=5", "--timeout=2s", "--until-direct=true", peer])

    def measure_latency(self):
        if not self.approved or self.phone is None:
            return
        if self.probe is not None:
            self.latency_ms = None
            self.update_latency_tip()
        self.probe = secrets.token_bytes(8)
        self.phone.ping(self.probe)

    def receive_pong(self, socket, elapsed, payload):
        if self.approved and socket is self.phone and self.probe == bytes(payload):
            self.probe = None
            self.latency_ms = max(1, elapsed)
            if self.tailscale_peer() and time.monotonic() >= self.next_path_sample:
                self.try_direct(sample=True)
            self.update_latency_tip()

    def update_latency_tip(self):
        self.update_route_status()
        active = sharing_windows()
        badge = self.sharing_badge
        if badge is not None and not sip.isdeleted(badge):
            owner = self.parent()
            set_phone_tip(badge, [w for w in active if w.parent() is owner])
            if self in badge.rows:
                badge.update_row(self)
        for window in QApplication.topLevelWidgets():
            button = getattr(window, "phone_btn", None)
            if button is not None and not sip.isdeleted(button):
                set_phone_tip(button, active)

    def wait_for_phone(self):
        self.reset_route()
        self.probe_timer.stop()
        self.probe = self.latency_ms = None
        self.pair_another.show()
        self.hide_button.show()
        self.deadline = float("inf")
        self.last = None
        self.approved = False
        self.status.setText(label("等待手机连接。点 × 隐藏，保持共享。", "Waiting for phone. × hides this window and keeps sharing."))
        self.publish_state()

    def listen(self):
        if self.lock_blocks_sharing(self.listen):
            return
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
            self.qr.show()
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
            self.retry_timer.stop()
            self.save_attempts = 0
            self.settings_warning.hide()
            self.retry_save.hide()
            self.device_file = new_device_file()
            self.relay_routes = []
            self.project_group_key = secrets.token_bytes(16)
            self.saved_projects = None
            self.autostart.setChecked(False)
            self.autostart.hide()
            self.update_startup_note()
            self.nickname.clear()
            self.scrollback.setChecked(False)
            self.share_presets.setChecked(False)
            self.revoke.hide()
            self.remember.show()
            self.update_device_label()
            self.follow.setChecked(False)
            self.multiple.setChecked(False)
            self.window_list.setChecked(False)
            self.same_project.setChecked(False)
            self.control.setChecked(False)
            self.control.setEnabled(False)
        self.close_button.setText(label("取消配对", "Cancel pairing"))
        self.status.setText(label("请用手机扫码，5 分钟内有效。", "Scan with the phone within 5 minutes."))
        self.deadline = time.monotonic() + 300
        self.timer.start(500)

    def accept_phone(self):
        socket = self.server.nextPendingConnection()
        if socket is None:
            return
        socket.setParent(self)
        if len(self.clients) >= (5 if self.relay_routes else 4) or not (self.secret or self.persistent):
            socket.abort()
            socket.deleteLater()
            return
        self.clients.add(socket)
        socket.setMaxAllowedIncomingFrameSize(8192)
        socket.setMaxAllowedIncomingMessageSize(8192)
        socket.disconnected.connect(lambda: self.drop(socket))
        socket.pong.connect(lambda elapsed, payload: self.receive_pong(socket, elapsed, payload))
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
            self.page_cursor = None
            if self.approved:
                self.notify_connection(False)
            self.cancel_image()
            self.background_grants.clear()
            self.phone = None
            if self.persistent:
                self.wait_for_phone()
            else:
                self.reject()

    def note_action(self):
        self.last_action = dt.datetime.now().strftime("%H:%M:%S")

    @staticmethod
    def input_turn(term):
        turn = getattr(term, "_phone_input", None)
        if turn and turn.backend is term._backend and (turn.pending or time.monotonic() < turn.protected_until):
            return turn
        return None

    def input_busy(self, term):
        turn = self.input_turn(term)
        return bool(turn and turn.owner is not self.input_owner)

    def note_input(self, term, *, released=False, text=True):
        self.note_action()
        previous = self.input_turn(term)
        ticket = secrets.token_hex(12) if text else None
        pending = text or bool(previous and previous.pending)
        term._phone_input = None if released else InputTurn(term._backend, self.input_owner, pending, ticket)
        if not previous or previous.owner is not self.input_owner or released:
            self.notify_input(term)
        return ticket

    def notify_input(self, term):
        if not safety_store().value("showInputNotice", False, type=bool):
            return
        for key, (owner, pane, _) in self.targets.items():
            if pane is term and not sip.isdeleted(owner):
                name = self.phone_name()[:60]
                notice = label(f"手机操作 · {name}", f"Phone activity · {name}")
                owner.statusBar().showMessage(notice + " · " + self.name(key), 2500)
                break

    def release_turn(self, term):
        if sip.isdeleted(term):
            return
        turn = self.input_turn(term)
        if turn and turn.pending and turn.owner is self.input_owner:
            # Releasing ownership never clears the actual terminal input line.
            term._phone_input = InputTurn(term._backend, None, True, protected_until=0)

    def held_turns(self):
        held = {}
        for key, target in self.targets.items():
            if self.target_valid(target):
                turn = self.input_turn(target[1])
                if turn and turn.pending and turn.owner is self.input_owner:
                    held[key] = turn.revision
        return held

    def change_input_owner(self, term, message):
        turn = self.input_turn(term)
        if not turn or not turn.pending or message.get("revision") != turn.revision:
            return False
        if message["inputAction"] == "release" and turn.owner is self.input_owner:
            self.release_turn(term)
        elif (message["inputAction"] == "take" and turn.owner is not self.input_owner
              and time.monotonic() >= turn.protected_until):
            term._phone_input = InputTurn(term._backend, self.input_owner, True)
            self.notify_input(term)
        else:
            return False
        self.note_action()
        return True

    def busy_reply(self, term):
        turn = self.input_turn(term)
        if turn and not turn.pending:
            return {"accepted": False, "inputBusy": True, "reason": "终端正在接收按键，请稍后重试"}
        if turn and turn.owner is DESKTOP:
            return {"accepted": False, "inputBusy": True, "reason": "电脑正在输入，请稍后核对终端再试"}
        if turn and turn.owner is None:
            return {"accepted": False, "inputBusy": True, "reason": "输入行已保留，本次未接管，请核对终端后重试"}
        return {"accepted": False, "inputBusy": True, "reason": "另一部手机正在输入，请核对终端后再试"}

    def approved_connection(self, socket, key):
        return (not self.expired() and not self.temporary_read_only and not controls_paused()
                and self.approved and socket is self.phone
                and socket in self.clients and self.valid() and time.monotonic() < self.deadline
                and self.selected == key)

    def can_control(self, socket, key):
        return self.control.isChecked() and self.approved_connection(socket, key)

    def permits(self, socket, key):
        return (self.can_control(socket, key) and key in self.targets
                and self.target_valid(self.targets[key]))

    def permits_preview(self, socket, key):
        return (self.modern and self.approved_connection(socket, key)
                and (key not in self.targets or self.target_valid(self.targets[key])))

    def permits_launch(self, socket, key):
        return (self.launch.isChecked() and self.can_control(socket, key)
                and (key not in self.targets or self.target_valid(self.targets[key])))

    def cancel_image(self):
        if self.image_job is None:
            return
        future, socket, _, _ = self.image_job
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
                or not TARGET_BYTES < len(payload) <= MAX_IMAGE + TARGET_BYTES + PHOTO_HEADER
                or bytes(payload[:TARGET_BYTES]) != key.encode()):
            socket.sendTextMessage('{"accepted":false}')
            return
        term = self.targets[key][1]
        if self.input_busy(term):
            socket.sendTextMessage(json.dumps(self.busy_reply(term)))
            return
        if not self.image_target_is_local(key):
            socket.sendTextMessage(json.dumps({"accepted": False, "reason": "图片仅支持本地终端"}))
            return
        jpeg = bytes(payload[TARGET_BYTES:])
        receipt = None
        if jpeg.startswith(b"STI1"):
            token, jpeg = jpeg[4:PHOTO_HEADER], jpeg[PHOTO_HEADER:]
            if len(token) != 16 or not 0 < len(jpeg) <= MAX_IMAGE:
                socket.sendTextMessage('{"accepted":false}')
                return
            # Keep only receipts for this live process across websocket reconnects.
            backend = self.targets[key][2]
            previous, receipts = getattr(term, "_phone_receipts", (None, {}))
            if previous is not backend:
                receipts = {}
                term._phone_receipts = backend, receipts
            digest = hashlib.sha256(jpeg).digest()
            if token in receipts:
                socket.sendTextMessage(json.dumps({"accepted": receipts[token] == digest}))
                return
            receipt = receipts, token, digest
        future = term._get_clipboard_executor().submit(
            save_phone_image, jpeg, term._image_save_candidates())
        self.image_job = future, socket, key, receipt
        self.image_timer.start(40)

    def finish_image(self):
        if not self.image_job:
            return
        future, socket, key, receipt = self.image_job
        if not future.done():
            return
        self.image_job = None
        self.image_timer.stop()
        path = future.result() if not future.cancelled() and future.exception() is None else None
        reply = {"accepted": False}
        if path and self.permits(socket, key):
            term = self.targets[key][1]
            # SSH can start inside the original PTY while the worker is encoding.
            if self.input_busy(term):
                reply = self.busy_reply(term)
            elif not self.image_target_is_local(key):
                reply["reason"] = "图片仅支持本地终端"
            elif getattr(term, "_native_paste_queue", None):
                reply["reason"] = "电脑仍在粘贴，请稍后重试"
            else:
                with phone_write(term):
                    reply["accepted"] = term._type_media_path(path, "", " ", path)
                if reply["accepted"]:
                    if receipt:
                        receipts, token, digest = receipt
                        if len(receipts) >= 512:
                            del receipts[next(iter(receipts))]
                        receipts[token] = digest
                    self.note_input(term)
        elif not path:
            reply["reason"] = "电脑无法保存图片，请检查图片格式和磁盘空间"
        if not reply["accepted"]:
            discard_image(future)
        if socket is self.phone and socket in self.clients:
            socket.sendTextMessage(json.dumps(reply))

    def locate(self, socket, key):
        if (not self.modern or not self.permits(socket, key) or QApplication.activeModalWidget()
                or (self.last_location is not None and time.monotonic() - self.last_location < 1)):
            return False
        owner, term, _ = self.targets[key]
        index = next((i for i, group in owner.tab_terminals.items() if term in group), None)
        if index is None:
            return False
        import drag_feedback
        from window_navigator import WindowNavigatorPanel
        self.last_location = time.monotonic()
        drag_feedback.restore_zoom(owner)
        owner._focus_terminal_tab(index, preferred=term)
        WindowNavigatorPanel._activate_window(owner)
        if not self.permits(socket, key) or not term.isVisibleTo(owner):
            return False
        term.setFocus()
        marker = QWidget(term)
        marker.setObjectName("phoneLocation")
        marker.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        marker.setStyleSheet("QWidget#phoneLocation { border: 3px solid #ffae50; background: transparent; }")
        marker.setGeometry(term.rect())
        marker.show()
        marker.raise_()
        QTimer.singleShot(1500, marker.deleteLater)
        return True

    def history_changed(self):
        self.page_cursor = None
        self.refresh_if_active()

    @staticmethod
    def supports_phone_wheel(screen):
        # 1006 alone selects the SGR encoding, without enabling mouse reports.
        return (getattr(screen, "_in_alt_screen", False)
                and bool(getattr(screen, "_active_mouse_modes", set()) & {1000, 1002, 1003}))

    @staticmethod
    def mouse_scope(term):
        screen = term.screen
        if not getattr(screen, "_active_mouse_modes", set()) & {1000, 1002, 1003}:
            return None
        if not getattr(term, "_mouse_click_forward_enabled", False):
            return ""
        # A click belongs to one buffer, reporting mode and grid geometry.
        scope = (screen.columns, screen.lines, screen._in_alt_screen,
                 getattr(screen, "_tracked_mode_gen", 0), getattr(screen, "_phone_alt_id", None))
        previous = getattr(screen, "_phone_mouse_scope", None)
        if not previous or previous[0] != scope:
            screen._phone_mouse_scope = (scope, secrets.token_hex(12))
        return screen._phone_mouse_scope[1]

    @staticmethod
    def click_sequence(screen, message):
        # The phone reports a UTF-16 offset. Resolve it against actual cells,
        # including empty continuations, rather than guessing glyph widths.
        row, offset = message.get("row"), message.get("offset")
        if type(row) is not int or type(offset) is not int or not 0 <= row < screen.lines or offset < 0:
            return None
        line = screen.buffer.get(row, {})
        data = [cell.data if (cell := line.get(x)) is not None else " " for x in range(screen.columns)]
        text = "".join(data).rstrip()
        if not text or hashlib.sha256(text.encode()).hexdigest() != message.get("rowHash"):
            return None
        units = 0
        for x, value in enumerate(data):
            if not value:
                continue
            if units == offset:
                if units >= len(text.encode("utf-16-le")) // 2:
                    return None
                prefix = f"\x1b[<0;{x + 1};{row + 1}"
                return (prefix + "M" + prefix + "m").encode()
            units += len(value) if value.isascii() else len(value.encode("utf-16-le")) // 2
            if units > offset:
                break
        return None

    def forward_mouse_event(self, socket, message):
        """Forward a wheel step or an atomic left press/release to the live TUI."""
        click = "click" in message
        ticket = message.get("click" if click else "history")
        if not isinstance(ticket, str) or len(ticket) > 64:
            return
        key = self.selected
        ok = False
        if (self.modern and key == message.get("target") and self.permits(socket, key)
                and message.get("session") == self.session_id(key)
                and (click or (self.scrollback.isChecked() and message.get("wheel") in ("up", "down")))
                and not self.pending_launch
                and self.image_job is None and socket.bytesToWrite() < 65536):
            term = self.targets[key][1]
            if (not self.input_busy(term) and not getattr(term, "_native_paste_queue", None)
                    and getattr(term, "_native_paste_process", None) is None
                    and term._screen_lock.acquire(blocking=False)):
                try:
                    screen = term.screen
                    token = getattr(screen, "_phone_alt_id", None)
                    seq = None
                    if click:
                        scope = self.mouse_scope(term)
                        if (scope and scope == message.get("mouseScope") and self.last
                                and scope == self.last.get("mouseScope") and "wheel" not in message):
                            seq = self.click_sequence(screen, message)
                    elif token and token == message.get("altScreen") and self.supports_phone_wheel(screen):
                        button = 64 if message["wheel"] == "up" else 65
                        seq = f"\x1b[<{button};{screen.columns // 2 + 1};{screen.lines // 2 + 1}M".encode() * 3
                    if seq and not getattr(term, "_is_selecting", False):
                        with phone_write(term):
                            ok = bool(term._write_to_backend(seq))
                finally:
                    term._screen_lock.release()
        if ok:
            self.note_action()
            # Don't postpone the first paint during a burst. Also pick up
            # the final TUI redraw if it arrives after that paint.
            if not self.echo_timer.isActive():
                self.echo_timer.start(24)
            self.wheel_tail.start(90)
        reply = {"click": ticket, "clicked": ok} if click else {"history": ticket, "scrolled": ok}
        socket.sendTextMessage(json.dumps(reply))

    def preset_catalog(self, key, session):
        # Use the same in-memory project as the desktop palette. Never read files
        # from a path supplied by a client, or include history and usage records.
        owner = self.targets[key][0]
        directory = getattr(owner, "_window_cwd", None)
        rows, omitted, size = [], 0, 0
        for scope, presets in (("project", getattr(owner, "local_presets", []) if directory else []),
                               ("global", getattr(owner, "presets", []))):
            for index, preset in enumerate(presets):
                commands = preset.get("commands") if isinstance(preset, dict) else None
                if not isinstance(commands, list) or not commands or not all(isinstance(c, str) for c in commands):
                    omitted += 1
                    continue
                text = "\n".join(commands)
                name = str(preset.get("name") or "未命名")
                if (not text.strip() or len(text) > 16384 or len(name) > 256
                        or any(c != "\n" and unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"}
                               for c in text) or any(unicodedata.category(c) in {"Cc", "Cs"} for c in name)):
                    omitted += 1
                    continue
                row = dict(scope=scope, title=name, text=text)
                length = len(json.dumps(row)) + 64
                if size + length > 256 * 1024:
                    omitted += 1
                    continue
                size += length
                identity = [self.connection_id, key, session, str(directory), index, row]
                row["id"] = hashlib.blake2s(json.dumps(identity).encode(), key=self.project_group_key,
                                             digest_size=16).hexdigest()
                rows.append(row)
        version = hashlib.blake2s("".join(row["id"] for row in rows).encode(), digest_size=16).hexdigest()
        return dict(items=rows, version=version, omitted=omitted, project=Path(directory).name if directory else "")

    def preset_blocker(self, key):
        owner, term, backend = self.targets[key]
        if (self.input_turn(term) or getattr(term, "_native_paste_queue", None)
                or getattr(term, "_preset_pending", False) or getattr(term, "input_buffer", "")):
            return "终端有未完成的输入，请先处理"
        if getattr(term.screen, "_in_alt_screen", False) or phone_input_program(term) != "shell":
            return "请切换到空闲的本地 Shell 后执行"
        directory = getattr(owner, "_window_cwd", None)
        cwd = preset_shell_directory(backend)
        if not directory or not cwd or Path(directory) != Path(cwd):
            return "无法确认 Shell 位于当前项目目录，请核对工作目录"
        return ""

    def phone_presets(self, socket, message):
        listing = "presetList" in message
        action = "presetList" if listing else "runPreset"
        token, key, session = (message.get(k) for k in (action, "target", "session"))
        reply = {"presetList": token} if listing else {"accepted": False}
        if not isinstance(token, str) or not 1 <= len(token) <= 64:
            return
        version = message.pop("version", None) if listing else None
        if (set(message) != {action, "target", "session"} or self._background_busy
                or not self.modern or not self.share_presets.isChecked()
                or not self.permits(socket, key) or session != self.session_id(key)):
            reply["reason"] = "终端或快捷命令共享权限已变化，请重新打开"
        else:
            catalog = self.preset_catalog(key, session)
            blocker = self.preset_blocker(key)
            if listing:
                if version == catalog["version"]:
                    del catalog["items"]
                reply.update(catalog, blocker=blocker)
            elif blocker:
                reply["reason"] = blocker
            else:
                row = next((item for item in catalog["items"] if item["id"] == token), None)
                if not row:
                    reply["reason"] = "命令或项目已变化，请刷新后重新确认"
                else:
                    term = self.targets[key][1]
                    # One write, no queued callbacks that might outlive the validated shell.
                    data = (row["text"].replace("\n", "\r") + "\r").encode()
                    with phone_write(term):
                        sent = term._write_to_backend(data)
                    if sent:
                        self.note_input(term, released=True, text=False)
                        reply.update(accepted=True, presetSent=True)
                        self.echo_timer.start(55)
                    else:
                        reply["reason"] = "未确认写入，请核对终端后再试"
        socket.sendTextMessage(json.dumps(reply))

    def read_page(self, socket, message):
        ticket = message.get("history")
        if not isinstance(ticket, str) or len(ticket) > 64:
            return
        result = {"error": "unavailable"}
        key = self.selected
        if (self.modern and self.approved and self.scrollback.isChecked()
                and key in self.targets and key == message.get("target")
                and self.target_valid(self.targets[key]) and socket.bytesToWrite() < 65536
                and message.get("session") == self.session_id(key)):
            before = message.get("before")
            cursor = self.page_cursor if before else None
            if before == "" or (cursor and before == cursor.token):
                term = self.targets[key][1]
                result = {"error": "busy"}
                if term._screen_lock.acquire(blocking=False):
                    try:
                        result, self.page_cursor = scrollback_page(term, self.session_id(key), cursor)
                    finally:
                        term._screen_lock.release()
            else:
                result = {"error": "changed"}
        socket.sendTextMessage(json.dumps(dict(result, history=ticket), ensure_ascii=False))

    def peek_pane(self, socket, message):
        # One visible screen, without selecting the pane, consuming unread
        # output, touching the history cursor or taking the input turn.
        ticket, key = message.get("peek"), message.get("target")
        if not isinstance(ticket, str) or not 1 <= len(ticket) <= 64:
            return
        reply = {"peek": ticket}
        now = time.monotonic()
        if (set(message) == {"peek", "target", "session"}
                and isinstance(key, str) and key in self.targets
                and self.permits_preview(socket, self.selected)
                and not self._background_busy and socket.bytesToWrite() <= 65536
                and self.target_valid(self.targets[key]) and self.session_id(key) == message["session"]
                and now >= self.next_peek):
            self.next_peek = now + 0.25
            term = self.targets[key][1]
            if term._screen_lock.acquire(blocking=False):
                try:
                    text, _ = phone_screen(term.screen, False)
                    reply["snapshot"] = text[-8192:]
                finally:
                    term._screen_lock.release()
        socket.sendTextMessage(json.dumps(reply, ensure_ascii=False))

    def reset_stream(self, login):
        self.next_peek = 0.0
        self.page_cursor = None
        self.colors_enabled = login.get("colors") == "1"
        self.last_frame_at = 0.0
        self.economy_frames = False
        self.frame_ack = login.get("frameAck") == "1"
        self.inflight = None
        self.deferred = False
        self.missing_session = False

    def receive(self, socket, raw):
        if self.expire_if_due():
            return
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
            overview = set(message) == {"overview"}
            token = message.get("overview" if overview else "resume")
            if (not isinstance(token, str) or not token.isascii() or not self.device_hash
                    or not secrets.compare_digest(hashlib.sha256(token.encode()).hexdigest(), self.device_hash)):
                if message.get("diagnose") == "1" and isinstance(token, str):
                    self.clients.discard(socket)
                    socket.sendTextMessage('{"pairingRejected":true}')
                    socket.close()
                else:
                    socket.abort()
                return
            if "prepareFrom" in message or "handoverFrom" in message:
                preparing = "prepareFrom" in message
                expected = message.get("prepareFrom" if preparing else "handoverFrom")
                if (not self.approved or not self.phone or not self.connection_id
                        or expected != self.connection_id or
                        (not preparing and getattr(socket, "_prepared_id", None) != expected)):
                    socket.abort()
                    return
                if preparing:
                    socket._prepared_id = expected
                    socket.sendTextMessage(json.dumps({"prepared": expected}))
                    return
            if overview:
                # A short-lived authenticated query must never replace a live
                # terminal, grant input, mark output read or renew the lease.
                states = [self.pane_state(key) for key, target in self.targets.items() if self.target_valid(target)]
                counts = {"total": len(states), "waiting": states.count("waiting"),
                          "running": sum(s in ("running", "submitted", "output") for s in states),
                          "failed": states.count("failed")}
                self.clients.discard(socket)
                socket.sendTextMessage(json.dumps({"overview": counts}))
                socket.close()
                return
            previous = self.phone
            self.log_connection("replaced")
            self.cancel_image()
            self.background_grants.clear()
            self.phone = socket
            self.deadline = time.monotonic() + 30
            if previous is not None:
                previous.abort()
            self.modern = True
            self.reset_stream(message)
            previous_pane = message.get("lastPane")
            if isinstance(previous_pane, str) and previous_pane:
                self.prune()
                self.selected = next((key for key in self.targets if self.session_id(key) == previous_pane),
                                     secrets.token_hex(12))
                self.missing_session = self.selected not in self.targets
            self.last = None
            self.approve()
            return
        if self.phone is None:
            token = message.get("secret")
            if not self.secret or not isinstance(token, str) or not token.isascii() or not secrets.compare_digest(token, self.secret):
                socket.abort()
                return
            self.secret = ""
            self.background_grants.clear()
            self.phone = socket
            self.modern = message.get("v") == 2
            self.reset_stream(message)
            if not self.modern:
                self.server.close()
                self.remember.setChecked(False)
                self.remember.hide()
            self.qr.clear()
            self.qr.hide()
            self.pages.setCurrentIndex(0)
            code = f"{secrets.randbelow(1000000):06d}"
            self.status.setText(label("请核对手机上的数字 ", "Check the code on your phone ") + code)
            self.allow.show()
            socket.sendTextMessage(json.dumps({"code": code}))
            return
        if socket is not self.phone:
            socket.abort()
            return
        if self.approved and self.frame_ack and "seenFrame" in message and set(message) <= {"seenFrame", "economy"}:
            if self.inflight and message["seenFrame"] == self.inflight[0]:
                self.economy_frames = message.get("economy") is True
                self.inflight = None
                if self.deferred:
                    self.deferred = False
                    self.refresh_if_connected()
            return
        if message == {"ping": True}:
            if self.approved:
                self.deadline = time.monotonic() + 30
            socket.sendTextMessage('{"pong":true}')
            return
        self.prune()
        if "presetList" in message or "runPreset" in message:
            self.phone_presets(socket, message)
            return
        if "peek" in message:
            self.peek_pane(socket, message)
            return
        if self._background_busy:
            socket.sendTextMessage('{"accepted":false}')
            return
        if "wheel" in message or "click" in message:
            self.forward_mouse_event(socket, message)
            return
        if "history" in message:
            self.read_page(socket, message)
            return
        if message.get("launch") in ("attach", "extend", "end", "preview"):
            self.background_action(socket, message)
            return
        if "launch" in message:
            self.start_tab(socket, message)
            return
        if self.image_job is not None or self.pending_launch:
            socket.sendTextMessage('{"accepted":false}')
            return
        if set(message) == {"locate"}:
            ok = self.locate(socket, message["locate"])
            if ok:
                self.note_action()
            socket.sendTextMessage(json.dumps({"accepted": ok, "located": ok,
                                               "reason": "暂时无法定位，请检查控制权限和电脑窗口"}))
            return
        if self.approved and self.modern and "select" in message:
            choice = message.get("select")
            if isinstance(choice, str) and choice in self.targets:
                self.selected = choice
                self.note_action()
                self.update_label()
            self.refresh_if_active()
            return
        target = message.pop("target", None) if self.modern else self.primary
        if self.selected not in self.targets:
            socket.sendTextMessage('{"accepted":false}')
            return
        term = self.targets[self.selected][1]
        if not self.permits(socket, target):
            socket.sendTextMessage('{"accepted":false}')
            return
        if self.modern and set(message) == {"inputAction", "revision"}:
            ok = self.change_input_owner(term, message)
            socket.sendTextMessage(json.dumps({"accepted": ok, "reason": "输入状态已变化，请重新核对终端"}))
            self.refresh_if_active()
            return
        if self.input_busy(term):
            socket.sendTextMessage(json.dumps(self.busy_reply(term)))
            return
        if "afterText" in message:
            state = self.input_turn(term)
            if not (self.modern and message.get("key") == "return" and state
                    and state.owner is self.input_owner and state.ticket
                    and message.pop("afterText") == state.ticket):
                socket.sendTextMessage(json.dumps({"accepted": False, "staleInput": True, "reason": "终端输入已变化，未发送回车"}))
                return
        reply = {}
        if self.modern and set(message) == {"paste"}:
            with phone_write(term):
                ok = phone_paste(term, message["paste"])
            if not ok:
                reply["reason"] = "需要支持整段粘贴的终端，且文字不能含控制字符"
        else:
            data = input_bytes(message, getattr(term.screen, "_decckm", False))
            with phone_write(term):
                ok = bool(data and term._write_to_backend(data))
        if ok:
            if message.get("key") == "return" and hasattr(term, "_record_command_mark"):
                term._record_command_mark()
            ticket = self.note_input(term, released=message.get("key") in ("return", "interrupt"),
                                     text="key" not in message)
            if self.modern:
                # A release immediately after typing must use the new revision,
                # even before the next coalesced screen frame arrives.
                turn = self.input_turn(term)
                reply["inputRevision"] = turn.revision if turn and turn.pending else ""
                if ticket:
                    reply["inputTicket"] = ticket
            if self.modern and not self.echo_timer.isActive():
                self.echo_timer.start(55)
        socket.sendTextMessage(json.dumps(dict(reply, accepted=ok)))

    def approve(self):
        if self.expire_if_due():
            return
        if self.phone is None or time.monotonic() >= self.deadline:
            self.reject()
            return
        initial = not self.persistent
        if not self.persistent and self.modern and self.remember.isChecked():
            token = secrets.token_urlsafe(32)
            self.device_hash = hashlib.sha256(token.encode()).hexdigest()
            try:
                if self.device_file.exists():
                    raise FileExistsError()
                record = dict(self.identity, hash=self.device_hash, host=self.host.currentText(),
                              port=self.server.serverPort(), name=self.nickname.text().strip(),
                              settings=self.settings(), duration=self.duration.currentData(),
                              window_list=self.window_list.isChecked(), same_project=self.same_project.isChecked(),
                              share_presets=self.share_presets.isChecked(),
                              codex_profiles=self.codex_profiles.isChecked(), codex_full=self.codex_full.isChecked(),
                              project_salt=self.project_group_key.hex(), scrollback=self.scrollback.isChecked(),
                              follow=self.follow.isChecked(), follow_ssh=self.follow_ssh.isChecked())

                def save_new(path, protected):
                    if path.exists() or time.monotonic() >= self.deadline:
                        raise OSError("Pairing changed or expired")
                    save_device(path, protected)

                mobile_keys.save(self.device_file, record, save_new)
            except mobile_keys.StorageError:
                self.remember.setChecked(False)
                self.status.setText(label("无法保护配对密钥。请解锁系统凭据库后勾选重试，或再次允许以临时配对。",
                                          "Unlock the system credential store and select Remember again, or approve again to pair temporarily."))
                return
            except OSError:
                self.remember.setChecked(False)
                self.status.setText(label("保存失败，可重新点击允许进行临时配对。", "Save failed. Approve again for temporary pairing."))
                return
            self.persistent = True
            self.settings_hash = self.device_hash
            self.remember_device()
            self.advertise()
            self.revoke.show()
            self.autostart.show()
            self.phone.sendTextMessage(json.dumps({"credential": token}))
        if not self.persistent:
            self.server.close()
        self.identity = None
        self.remember.hide()
        self.approved = True
        self.next_maintenance = 0
        self.connected_at = time.monotonic()
        if initial:
            self.begin_duration()
        self.probe = self.latency_ms = None
        self.update_route_status()
        self.measure_latency()
        self.probe_timer.start()
        self.connection_id = secrets.token_hex(6)
        self.notify_connection(True)
        self.saved_port = self.server.serverPort() or getattr(self, "saved_port", 0)
        self.update_device_label()
        self.pair_another.show()
        self.hide_button.show()
        if self.modern:
            self.phone.setMaxAllowedIncomingFrameSize(MAX_IMAGE + TARGET_BYTES + PHOTO_HEADER)
            self.phone.setMaxAllowedIncomingMessageSize(MAX_IMAGE + TARGET_BYTES + PHOTO_HEADER)
        self.sync_watches()
        self.deadline = time.monotonic() + 30
        self.allow.hide()
        self.control.setEnabled(True)
        self.status.setText(label("已连接。点 × 隐藏，保持共享。", "Connected. × hides this window and keeps sharing."))
        self.publish_state()
        self.refresh()

    def session_id(self, key):
        # The backend lives for exactly one process. A new share issues fresh
        # command targets, but can recognize that same process for viewing.
        backend = self.targets[key][2]
        if not hasattr(backend, "_phone_session"):
            try:
                backend._phone_session = secrets.token_hex(16)
            except AttributeError:
                return key
        return backend._phone_session

    def pane_state(self, key):
        term = self.targets[key][1]
        if getattr(term, "_last_interaction_sig", None) is not None:
            return "waiting"
        if getattr(term, "_had_output_activity", False):
            return "output"
        if state := getattr(term, "_shell_command_state", None):
            return state
        if getattr(term, "_pending_user_command", False):
            return "submitted"
        return "idle"

    def refresh(self):
        if self.expire_if_due():
            return
        self.update_expiry_prompt()
        if self.persistent and self.phone is not None and time.monotonic() >= self.deadline:
            self.phone.abort()
            return
        if not self.valid() or time.monotonic() >= self.deadline:
            self.reject()
            return
        self.prune()
        self.attach_started_terminal()
        if not self.approved or self.phone is None or self.phone.bytesToWrite() > 65536:
            return
        waiting = self.selected not in self.targets
        if not waiting:
            term = self.targets[self.selected][1]
        allowed = self.control.isChecked() and not self.temporary_read_only and not controls_paused()
        names = {}
        frame = {"control": allowed and not waiting}
        if self.temporary_read_only and self.modern:
            frame["temporaryReadOnly"] = True
        if controls_paused() and self.modern:
            frame["paused"] = True
        if self.modern:
            if self.expires_at is not None:
                frame["shareDeadline"] = self.expires_at
            frame["inputState"] = "idle"
            if not waiting and allowed and (turn := self.input_turn(term)):
                mine = turn.owner is self.input_owner
                if not mine:
                    frame["inputBusy"] = True
                    frame["inputState"] = "busy"
                    if turn.owner is not None:
                        frame["inputOwner"] = self.input_owner_name(turn, names)
                    remaining = turn.protected_until - time.monotonic()
                    if remaining > 0:
                        frame["takeIn" if turn.pending else "resumeIn"] = math.ceil(remaining)
                elif turn.pending:
                    frame["inputState"] = "mine"
                    if turn.ticket:
                        frame["returnTicket"] = turn.ticket
                if turn.pending and (mine or time.monotonic() >= turn.protected_until):
                    if not mine:
                        frame["inputState"] = "released" if turn.owner is None else "available"
                    frame["inputAction"] = "release" if mine else "take"
                    frame["inputRevision"] = turn.revision
            if not waiting and self.scrollback.isChecked():
                frame["scrollback"] = True
            frame["computer"] = self.computer_name
            frame["connectionID"] = self.connection_id
            frame["handover"] = self.persistent
            if self.persistent and self._relay and self._relay.overlay(self.host.currentText()):
                frame["desktopHost"] = self.host.currentText()
                frame["relayHosts"] = self.relay_hosts()
                peer = self.phone.peerAddress().toString()
                if self.transport and peer not in frame["relayHosts"]:
                    frame["desktopPath"] = self.transport
                if peer in frame["relayHosts"] and peer in self.relay_hops:
                    sampled, hops = self.relay_hops[peer]
                    if time.monotonic() - sampled < 90:
                        frame["relayHops"] = hops
            frame["canLocate"] = allowed and not waiting
            if self.advertisement and self.advertisement.dns:
                frame["magicDNS"] = self.advertisement.dns
            frame["events"] = list(self.events)
            frame["photoReceipts"] = True
            frame["adaptiveFrames"] = True
            frame["panePeek"] = True
            frame["images"] = allowed and not waiting and not getattr(term, "_ssh_recovery", None)
            if waiting:
                frame["waiting"] = True
                if self.missing_session:
                    frame["missingSession"] = True
            else:
                self.missing_session = False
                frame["session"] = self.session_id(self.selected)
                frame["presetAccess"] = allowed and self.share_presets.isChecked()
                if allowed and (program := phone_input_program(term)):
                    frame["inputProgram"] = program
            frame["target"] = self.selected
            if self.background_grants and self.permits_preview(self.phone, self.selected):
                self.refresh_background()
                frame["backgroundSessions"] = [
                    {"id": token, "name": row["title"] + " · " + token[-5:],
                     "rights": ",".join(sorted(row["rights"])), "preview": "1" if "preview" in row["rights"] else "0",
                     "expires": str(row["deadline"] or 0),
                     "memory": str(round(row["rss"] / 1048576)) if "rss" in row else "",
                     "cpu": str(round(row["cpu"])) if "cpu" in row else ""}
                    for token, row in self.background_grants.items()
                    if row["rights"] == {"preview"} or (allowed and self.launch.isChecked()
                                                         and Path(row["cwd"]) in self.projects.values())]
            if self.window_list.isChecked() and self.multiple.isChecked():
                frame["windows"] = self.window_rows(allowed)
            if allowed and self.codex_profiles.isChecked():
                frame["codexProfiles"] = [item[0] for item in self.codex_options().values()]
            frame["projects"] = ([{"id": key, "name": str(path)} for key, path in self.projects.items()]
                                 if self.launch.isChecked() and allowed else [])
        if self.modern and self.frame_ack:
            # Coalesce output only. Permission, selection and input changes
            # must still reach a slow reader without waiting on old output.
            now = time.monotonic()
            # Keep the normal 500 ms poll and fast input echo on healthy links.
            # On slow routes coalesce output for up to 1.5 s, without delaying
            # controls, deadlines, or the first frame after reconnect.
            rtt = self.latency_ms or 0
            interval = min(1.5, rtt / 500) if rtt >= 300 else 0
            waiting_ack = self.inflight and now < self.inflight[1]
            if (self.last and (waiting_ack or now - self.last_frame_at < interval)
                    and all(frame.get(k) == self.last.get(k) for k in (
                        "target", "session", "inputProgram", "waiting", "control", "paused", "temporaryReadOnly", "images",
                        "inputState", "inputRevision", "returnTicket", "shareDeadline", "projects", "windows", "backgroundSessions", "scrollback", "presetAccess", "codexProfiles"))):
                self.deferred = True
                return
        # Only render terminal cells when we can actually send this frame.
        colors = []
        screen_key = None
        if waiting:
            screen = (label("请选择共享终端。", "Select a shared terminal.") if self.targets else
                      label("已连接电脑，等待终端启动。", "Connected. Waiting for a terminal to start."))
            cursor = None
        else:
            if not term._screen_lock.acquire(blocking=False):
                return
            try:
                # Reuse only the display payload. Permissions, input state,
                # mouse scope and the list of panes must be recomputed.
                token = getattr(term.screen, "phone_frame_token", None)
                if token is not None:
                    pos = term.screen.cursor
                    screen_key = (token(), pos.x, pos.y, pos.hidden, self.modern,
                                  self.modern and self.colors_enabled, getattr(term, "_render_epoch", 0))
                if self.last and screen_key is not None and screen_key == self._last_screen_key:
                    screen, cursor = self.last["screen"], self.last.get("cursor")
                    colors = self.last.get("colors", [])
                else:
                    screen, cursor = phone_screen(term.screen, self.modern)
                    if self.modern and self.colors_enabled:
                        colors = screen_colors(term, screen)
                if frame.get("scrollback"):
                    frame["altScreen"] = ""
                    if getattr(term.screen, "_in_alt_screen", False):
                        if not getattr(term.screen, "_phone_alt_id", None):
                            term.screen._phone_alt_id = secrets.token_hex(12)
                        frame["altScreen"] = term.screen._phone_alt_id
                        if allowed and self.supports_phone_wheel(term.screen):
                            frame["wheelEnabled"] = True
                if self.modern and allowed and (scope := self.mouse_scope(term)) is not None:
                    frame["mouseScope"] = scope
            finally:
                term._screen_lock.release()
        frame["screen"] = screen
        if self.modern:
            frame["panes"] = [self.pane_info(key, include_input=allowed, names=names) for key in self.targets]
            self.update_label()
            frame["cursor"] = cursor
            if colors:
                frame["colors"] = colors
        state = frame
        self._last_screen_key = screen_key
        if state == self.last:
            if (self.timer.isActive() and self.timer.interval() == 500
                    and time.monotonic() - self._unchanged_since >= 30):
                self.timer.setInterval(1000)
            return
        self._unchanged_since = time.monotonic()
        poll_ms = 1000 if self.modern and self.frame_ack and self.economy_frames else 500
        if self.timer.isActive() and self.timer.interval() != poll_ms:
            self.timer.setInterval(poll_ms)
        if self.modern and self.frame_ack:
            serial = secrets.token_hex(8)
            self.last_frame_at = time.monotonic()
            self.inflight = (serial, self.last_frame_at + 2)
            self.deferred = False
            frame = dict(frame, frameID=serial)
        self.last = state
        if self.modern and self.expires_at is not None:
            # Remaining time is relative to the desktop. Keep the changing
            # value out of the snapshot comparison to avoid idle traffic.
            frame = dict(frame, remaining=max(0, self.remaining_seconds()))
        self.phone.sendTextMessage(json.dumps(frame, ensure_ascii=False))

    def finish_phone(self):
        self.background_grants.clear()
        socket = self.phone
        if not (self.modern and self.approved and socket in self.clients):
            return
        # Disable input before draining the last frame. The dialog can be
        # destroyed as soon as stop returns, so detach the closing connection.
        self.clients.discard(socket)
        self.phone = None
        for signal in (socket.textMessageReceived, socket.binaryMessageReceived, socket.pong, socket.disconnected):
            signal.disconnect()
        for timer in socket.findChildren(QTimer, options=Qt.FindChildOption.FindDirectChildrenOnly):
            timer.stop()
        socket.setParent(QApplication.instance())
        socket.disconnected.connect(socket.deleteLater)
        socket.sendTextMessage(json.dumps({"shareEnded": self.end_reason}))
        socket.close()
        QTimer.singleShot(1500, socket.deleteLater)

    def stop(self):
        self.reset_route()
        for _, term, _ in self.targets.values():
            self.release_turn(term)
        self.log_connection("stopped")
        self.finish_phone()
        self.temporary_read_only = False
        if self.persistent or self.approved:
            self.record_share(label("停止共享", "Sharing stopped"))
        self.expires_at = self.monotonic_end = None
        self.update_deadline()
        self._checking_lock = False
        self.retry_timer.stop()
        self.probe_timer.stop()
        self.probe = self.latency_ms = None
        self.network_timer.stop()
        if self.advertisement:
            self.advertisement.close()
            self.advertisement = None
        self.pair_another.hide()
        self.hide_button.hide()
        self.echo_timer.stop()
        self.wheel_tail.stop()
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
        update_phone_buttons()


def is_ssh_start(term):
    request = getattr(term, "_process_start_token", None)
    command = request[0] if request else []
    program = Path(command[0]).name.lower() if command else ""
    return bool(getattr(term, "_ssh_recovery", None)) or program in {"ssh", "ssh.exe"}


def terminal_promoted(term, previous):
    """Keep existing grants and input ownership for this exact PTY handoff."""
    backend = term._backend
    turn = getattr(term, "_phone_input", None)
    if turn and turn.backend is previous:
        turn.backend = backend
    source, receipts = getattr(term, "_phone_receipts", (None, None))
    if source is previous:
        term._phone_receipts = backend, receipts
    for share in sharing_windows():
        for key, (owner, pane, target) in share.targets.items():
            if pane is term and target is previous:
                share.targets[key] = (owner, term, backend)


def terminal_started(term):
    """Observe successful desktop starts only. Phone launches require finish_launch."""
    owner = getattr(term, "_owner_window", None)
    if owner is None or getattr(term, "_phone_created", False):
        return
    ssh = is_ssh_start(term)
    for share in sharing_windows():
        if share.modern or share.persistent:
            share.add_started_pane(owner, term, ssh)


def release_phone_window(owner):
    """Transfer the UI host after close is confirmed, keeping listeners and sockets alive."""
    peers = [w for w in QApplication.topLevelWidgets() if isinstance(w, type(owner))
             and w is not owner and not getattr(w, "_closing_in_progress", False)]
    for share in sharing_windows():
        if share.parent() is owner:
            if peers and not getattr(owner, "_batch_closing", False) and (share.modern or share.persistent):
                share.move_to_window(peers[0])
            else:
                share.reject()
        else:
            share.refresh()


def sharing_windows():
    return [w for w in QApplication.topLevelWidgets()
            if isinstance(w, Pairing) and (w.approved or w.persistent)]


class PhoneShareStatus(QPushButton):
    """One status entry per hosting window, independent of dialog visibility."""

    def __init__(self, owner):
        super().__init__(owner.statusBar())
        self.setObjectName("phoneShareStatus")
        self.setFlat(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.popup = QMenu(self)
        self.popup.setToolTipsVisible(True)
        self.rows = {}
        self.popup.aboutToHide.connect(self.rows.clear)
        self.popup.hovered.connect(self.highlight)
        self.clicked.connect(self.open_list)
        owner.statusBar().addPermanentWidget(self)

    def highlight(self, active):
        for action, *_ in self.rows.values():
            row = action.defaultWidget()
            color = self.hover_color if action is active else "transparent"
            row.setStyleSheet(f"#deviceRow {{ background-color: {color}; border-radius: 5px; }}")

    def sync(self, devices):
        if self.rows and self.rows.keys() != set(devices):
            self.popup.close()
        self.setVisible(bool(devices))
        if not devices:
            return
        from git_widget import _make_git_tool_icon
        self.setText(label("手机共享", "Phone sharing") + f" · {len(devices)}  ▾")
        color = phone_status_color(devices)
        if self.property("phoneColor") != color:
            self.setIcon(_make_git_tool_icon("phone", color, 16))
            self.setProperty("phoneColor", color)
        set_phone_tip(self, devices)
        for window in self.rows:
            self.update_row(window)

    def open_list(self):
        owner = self.window()
        devices = [w for w in sharing_windows() if w.parent() is owner]
        if not devices:
            return
        menu = self.popup
        menu.clear()
        from main_window_theme import menu_qss
        from themes import THEMES
        theme = THEMES.get(getattr(owner, "current_theme", ""), THEMES["午夜黑"])
        self.hover_color = theme["bg_hover"]
        menu.setStyleSheet(menu_qss(theme, padding="6px", radius="10px") + f"""
            QMenu QLabel {{ color: {theme['text']}; background: transparent; border: none; }}
            QMenu QLabel#deviceDetail {{ color: {theme['text_dim']}; }}
        """)
        menu.addAction(label("＋  配对新手机…", "＋  Pair new phone…"),
                       lambda: show_pairing(owner, device=new_device_file())).setObjectName("phonePair")
        menu.addSeparator()
        for window in sorted(devices, key=lambda w: (not w.approved, w.phone_name().casefold(), str(w.device_file))):
            action = QWidgetAction(menu)
            action.setObjectName("phoneDevice")
            row = QWidget()
            row.setObjectName("deviceRow")
            row.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            row.setMinimumWidth(max(318, menu.fontMetrics().horizontalAdvance("0") * 38))
            layout = QHBoxLayout(row)
            layout.setContentsMargins(14, 10, 14, 10)
            layout.setSpacing(10)
            dot, name, detail, status = (QLabel() for _ in range(4))
            for part in (dot, name, detail, status):
                part.setTextFormat(Qt.TextFormat.PlainText)
            font = name.font()
            font.setBold(True)
            name.setFont(font)
            detail.setObjectName("deviceDetail")
            status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            dot.setFixedSize(8, 8)
            layout.addWidget(dot)
            lines = QVBoxLayout()
            lines.setSpacing(3)
            lines.addWidget(name)
            lines.addWidget(detail)
            layout.addLayout(lines, 1)
            layout.addWidget(status)
            action.setDefaultWidget(row)
            action.triggered.connect(window.restore_window)
            menu.addAction(action)
            self.rows[window] = action, dot, name, detail, status
            self.update_row(window)
        menu.addSeparator()
        menu.addAction(label("管理共享设备…", "Manage shared devices…"),
                       lambda: show_overview(owner)).setObjectName("phoneOverview")
        size = menu.sizeHint()
        menu.popup(self.mapToGlobal(QPoint(self.width() - size.width(), -size.height() - 5)))

    def update_row(self, window):
        action, dot, name, detail, status = self.rows[window]
        title = window.nickname.text().strip() or label("未命名手机", "Unnamed phone")
        title = " ".join(title.split())
        name.setText(name.fontMetrics().elidedText(title, Qt.TextElideMode.ElideMiddle, 240))
        dot.setStyleSheet(f"background: {phone_status_color([window])}; border-radius: 4px")
        state = window.state_label()
        if window.approved and window.latency_ms is not None:
            state += f" · {window.latency_ms} ms"
        status.setText(state)
        host = window.host.currentText()
        port = window.server.serverPort() or getattr(window, "saved_port", None)
        if (window.approved and window.phone and not sip.isdeleted(window.phone)
                and window.phone.peerAddress().toString() in window.relay_hosts()):
            route = label("中继", "Relay")
        elif host and not QHostAddress(host).isNull():
            route = {"tailscale": "Tailscale", "lan": label("局域网", "LAN"),
                     "loopback": label("本机", "Local")}[network_kind(host.split("%")[0])]
        else:
            route = ""
        details = " · ".join(filter(None, [route, label(f"端口 {port}", f"Port {port}") if port else "",
                                          window.permission_text().split(" · ")[0]]))
        detail.setText(details)
        action.setText(f"{title} · {state} · {details}".replace("&", "&&"))
        action.setToolTip(window.summary())
        action.defaultWidget().setAccessibleName(f"{title} · {state} · {details}")


PHONE_COLORS = {"offline": "#ef4444", "connected": "#22c55e", "waiting": "#f59e0b"}


def phone_status_color(devices):
    states = {w.connection_state() for w in devices}
    return next((color for state, color in PHONE_COLORS.items() if state in states), "#959ba6")


def update_phone_button(button, active=None):
    from git_widget import _make_git_tool_icon
    if active is None:
        active = sharing_windows()
    color = phone_status_color(active)
    count = sum(w.connection_state() == "connected" for w in active)
    button.setProperty("connectedPhones", count)
    icon = _make_git_tool_icon("phone", color, 16)
    if count:
        # Keep the toolbar footprint fixed, including when the button is hidden.
        canvas = QPixmap(44, 40)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawPixmap(0, 4, icon.pixmap(32, 32))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#7ee7ba"))
        painter.drawRoundedRect(19, 0, 25, 22, 10, 10)
        font = painter.font()
        font.setBold(True)
        font.setPixelSize(17 if count < 10 else 14)
        painter.setFont(font)
        painter.setPen(QColor("#10241d"))
        painter.drawText(19, 0, 25, 22, Qt.AlignmentFlag.AlignCenter, str(count) if count < 100 else "99+")
        painter.end()
        canvas.setDevicePixelRatio(2)
        icon = QIcon(canvas)
    button.setIcon(icon)
    set_phone_tip(button, active)


def set_phone_tip(button, active):
    if active:
        count = len(active)
        title = label(f"手机共享 · {count} 台设备", f"Phone sharing · {count} device" if count == 1 else f"Phone sharing · {count} devices")
        connected = sum(w.connection_state() == "connected" for w in active)
        title += label(f" · {connected} 台已连接", f" · {connected} connected")
        tip = title + "\n\n" + "\n\n".join(sorted(w.summary() for w in active))
    else:
        tip = t("toolbar.phone_share")
    button.setToolTip(tip)
    button.setAccessibleName(tip)


def update_phone_buttons():
    if QApplication.closingDown():
        return
    active = sharing_windows()
    by_owner = {}
    for device in active:
        if device.connection_state() != "inactive":
            by_owner.setdefault(device.parent(), []).append(device)
    for window in QApplication.topLevelWidgets():
        hosted = by_owner.get(window, ())
        status = getattr(window, "_phone_share_status", None)
        if hosted and status is None:
            window._phone_share_status = status = PhoneShareStatus(window)
        if status is not None and not sip.isdeleted(status):
            status.sync(hosted)
        if isinstance(window, Pairing) and hasattr(window, "overview"):
            window.update_overview()
        button = getattr(window, "phone_btn", None)
        if button is not None and not sip.isdeleted(button):
            update_phone_button(button, active)


def add_phone_actions(menu, window, owner):
    def set_permission(box, enabled):
        if not sip.isdeleted(window) and window.connection_state() != "inactive" and box.isEnabled():
            box.setChecked(enabled)
            if owner is not window.parent() and not window.settings_warning.isHidden():
                owner.statusBar().showMessage(window.settings_warning.text(), 8000)

    menu.addAction(label("管理共享…", "Manage sharing…"), window.restore_window)
    for box, title in ((window.control, label("允许执行命令", "Allow commands")),
                       (window.launch, label("允许新建终端和 Codex", "Allow terminals and Codex"))):
        action = menu.addAction(title)
        action.setCheckable(True)
        action.setObjectName("phoneControlPermission" if box is window.control else "phoneLaunchPermission")
        action.setChecked(box.isChecked())
        action.setEnabled(box.isEnabled())
        action.triggered.connect(lambda enabled, option=box: set_permission(option, enabled))
    menu.addAction(window.read_only_action(window.temporary_read_only), window.toggle_read_only).setObjectName("phoneReadOnly")
    menu.addAction(label("停止共享", "Stop sharing"), window.reject)


class ShareOverview(QDialog):
    """One row per active listener. Never retain a stale row's permissions."""
    def __init__(self, owner):
        super().__init__(owner)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(label("共享状态总览", "Sharing overview"))
        self.resize(1120, 360)
        layout = QVBoxLayout(self)
        self.table = QTableWidget(0, 11)
        self.table.setHorizontalHeaderLabels([label("手机", "Phone"), label("状态", "Status"),
                                              label("权限", "Access"), label("延迟", "Latency"),
                                              label("剩余时间", "Remaining"), label("窗格", "Panes"),
                                              label("项目", "Project"), label("终端", "Terminal"),
                                              label("最近操作", "Last action"), label("输入权", "Input ownership"),
                                              label("已连接时长", "Connected for")])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        for column in (2, 6, 7):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table)
        self.empty = QLabel(label("当前没有共享中的手机", "No active shares"))
        layout.addWidget(self.empty)
        buttons = QHBoxLayout()
        self.manage = QPushButton(label("管理共享…", "Manage sharing…"))
        self.toggle = QPushButton()
        buttons.addWidget(self.manage)
        buttons.addWidget(self.toggle)
        self.release = QPushButton(label("释放输入权…", "Release input…"))
        self.release.setAutoDefault(False)
        self.release.clicked.connect(self.release_selected)
        self.release_pane = QPushButton(label("按窗格释放…", "Release by pane…"))
        self.release_pane.setAutoDefault(False)
        self.release_pane.clicked.connect(self.choose_pane)
        buttons.addWidget(self.release_pane)
        buttons.addWidget(self.release)
        layout.addLayout(buttons)
        self.windows = []
        self.table.currentCellChanged.connect(self.buttons)
        self.table.cellDoubleClicked.connect(self.open_selected)
        self.manage.clicked.connect(self.open_selected)
        self.toggle.clicked.connect(self.toggle_selected)
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def selected(self):
        row = self.table.currentRow()
        if 0 <= row < len(self.windows):
            window = self.windows[row]
            if not sip.isdeleted(window) and (window.persistent or window.approved):
                return window
        return None

    def buttons(self):
        window = self.selected()
        held = window.held_turns() if window else {}
        self.release.setEnabled(bool(held))
        self.release_pane.setEnabled(len(held) > 1)
        self.manage.setEnabled(window is not None)
        self.toggle.setEnabled(window is not None)
        self.toggle.setText(Pairing.read_only_action(window is not None and window.temporary_read_only))

    def choose_pane(self):
        window = self.selected()
        if not window:
            return
        menu = QMenu(self)
        choices = {}
        for number, (key, revision) in enumerate(window.held_turns().items(), 1):
            title = window.name(key).replace("&", "&&")
            choices[menu.addAction(f"{number}. {title}")] = (key, revision)
        action = menu.exec(self.release_pane.mapToGlobal(self.release_pane.rect().bottomLeft()))
        if sip.isdeleted(self):
            return
        menu.deleteLater()
        if action in choices and self.selected() is window:
            key, revision = choices[action]
            if window.held_turns().get(key) == revision:
                self.confirm_release(window, {key: revision})
            else:
                self.release_changed()

    def release_changed(self):
        self.parent().statusBar().showMessage(label("输入状态已变化，未释放。", "Input changed. Nothing released."), 5000)

    def release_selected(self):
        window = self.selected()
        if not window or not (held := window.held_turns()):
            return
        self.confirm_release(window, held, all_panes=True)

    def confirm_release(self, window, held, *, all_panes=False):
        message = label(
            f"释放「{window.phone_name()}」在 {len(held)} 个终端的输入权？输入行会保留，其他设备可继续输入。",
            f"Release input for {window.phone_name()} in {len(held)} terminal(s)? Input stays on screen. Phones must confirm takeover.")
        if not all_panes:
            message += "\n" + window.name(next(iter(held)))
        answer = QMessageBox.question(self, self.windowTitle(), message,
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No)
        if sip.isdeleted(self) or answer != QMessageBox.StandardButton.Yes:
            return
        current = window.held_turns() if self.selected() is window else {}
        unchanged = current == held if all_panes else held.items() <= current.items()
        if unchanged:
            for key in held:
                window.release_turn(window.targets[key][1])
            window.record_share(label("电脑释放输入权", "Input released on desktop"))
            window.refresh_if_active()
        else:
            self.release_changed()
        self.refresh()

    def toggle_selected(self):
        window = self.selected()
        if window:
            window.toggle_read_only()
        self.refresh()

    def open_selected(self):
        window = self.selected()
        if window:
            window.restore_window()

    def refresh(self):
        current = self.selected()
        windows = sorted(sharing_windows(), key=lambda w: (w.phone_name(), str(w.device_file)))
        if self.windows != windows:
            self.windows = windows
            self.table.setRowCount(len(windows))
            self.table.setCurrentCell(windows.index(current) if current in windows else (0 if windows else -1), 0)
        self.empty.setVisible(not windows)
        for row, window in enumerate(windows):
            remaining = label("持续共享", "Until stopped")
            if window.expires_at is not None:
                seconds = max(0, int(window.remaining_seconds()))
                remaining = str(dt.timedelta(seconds=seconds))
            latency = f"{window.latency_ms} ms" if window.approved and window.latency_ms is not None else "—"
            project = terminal = "—"
            target = window.targets.get(window.selected)
            if window.approved and target and window.target_valid(target):
                owner, term, _ = target
                cwd = getattr(term, "_working_dir", None) or getattr(owner, "_window_cwd", None)
                project = Path(cwd).name if cwd else "—"
                terminal = window.name(window.selected)
            held = window.held_turns()
            state = label(f"持有 · {len(held)}", f"Held · {len(held)}") if held else "—"
            if not held and target and window.target_valid(target):
                turn = window.input_turn(target[1])
                if turn and turn.pending:
                    if turn.owner is DESKTOP:
                        state = label("电脑输入", "Desktop")
                    else:
                        holder = next((w.phone_name() for w in sharing_windows() if w.input_owner is turn.owner), None)
                        if turn.owner is None:
                            state = label("等待接管", "Unclaimed")
                        elif holder:
                            state = label(f"由 {holder} 输入", f"Held by {holder}")
                        else:
                            state = label("其他手机", "Other phone")
            elapsed = (str(dt.timedelta(seconds=int(time.monotonic() - window.connected_at)))
                       if window.approved and window.phone is not None else "—")
            values = (window.phone_name(), window.state_label(), window.permission_text(),
                      latency, remaining, str(len(window.targets)), project, terminal, window.last_action or "—", state, elapsed)
            for column, value in enumerate(values):
                item = self.table.item(row, column)
                if item is None:
                    item = QTableWidgetItem()
                    self.table.setItem(row, column, item)
                if item.text() != value:
                    item.setText(value)
                if column == 9:
                    item.setToolTip("\n".join(window.name(key) for key in held) or state)
                else:
                    item.setToolTip(value if column in (6, 7) else window.summary())
        self.buttons()


def show_overview(owner):
    dialog = owner.findChild(ShareOverview, options=Qt.FindChildOption.FindDirectChildrenOnly)
    if not dialog:
        dialog = ShareOverview(owner)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()


def needs_lock_check():
    return any(isinstance(w, Pairing) and (w.approved or w.persistent or w.secret or w.phone)
               for w in QApplication.topLevelWidgets())


def lock_monitor():
    app = QApplication.instance()
    if not hasattr(app, "_phone_lock"):
        monitor = app._phone_lock = LockMonitor(app, needs_lock_check)
        monitor.changed.connect(apply_lock_policy)
        mode = safety_store().value("lockPolicy", "keep")
        if mode in ("pause", "stop"):
            monitor.configure(mode)
    return app._phone_lock


def lock_stops_sharing():
    monitor = lock_monitor()
    return monitor.mode == "stop" and monitor.locked is not False


def apply_lock_policy():
    monitor = lock_monitor()
    if monitor.locked is None and not monitor.pending:
        for window in QApplication.topLevelWidgets():
            if hasattr(window, "statusBar"):
                window.statusBar().showMessage(label("无法判断锁屏状态，已按锁屏处理。",
                                                     "Lock state unavailable. Treating session as locked."), 10000)
    if lock_stops_sharing() and not monitor.pending:
        stop_all_shares()
    refresh_control()


def set_lock_policy(owner, mode):
    store = safety_store()
    store.setValue("lockPolicy", mode)
    store.sync()
    if store.status() != QSettings.Status.NoError:
        owner.statusBar().showMessage(label("锁屏设置未保存，当前策略不变。",
                                            "Lock setting not saved. Current policy unchanged."), 8000)
        return
    lock_monitor().configure(mode)


def controls_paused():
    return bool(QApplication.instance().property("phoneControlPaused")) or lock_monitor().locked is not False


def pause_phone_control(paused):
    # A runtime override, independent of each paired device's saved permissions.
    QApplication.instance().setProperty("phoneControlPaused", paused)
    refresh_control()


def refresh_control():
    paused = controls_paused()
    for window in QApplication.topLevelWidgets():
        if not isinstance(window, Pairing):
            continue
        if paused:
            window.cancel_image()
            if window.pending_launch:
                window.finish_launch(False)
        window.publish_state()
        window.refresh_if_active()


def stop_all_shares():
    lock_monitor().generation += 1
    for window in QApplication.topLevelWidgets():
        if isinstance(window, Pairing) and (window.approved or window.persistent or window.secret or window.phone
                                            or getattr(window, "_checking_lock", False)):
            window.reject()


def management_menu(parent, owner):
    menu = QMenu(label("手机共享管理", "Phone sharing controls"), parent)
    menu.setObjectName("phoneManagement")
    menu.aboutToShow.connect(lambda: fill_phone_menu(menu, owner.parent() if isinstance(owner, Pairing) else owner))
    return menu


def phone_menu(owner):
    menu = QMenu(owner)
    fill_phone_menu(menu, owner)
    return menu


def fill_phone_menu(menu, owner):
    for action in menu.actions():
        if action.menu():
            action.menu().deleteLater()
    menu.clear()
    active = sorted(sharing_windows(), key=lambda w: w.phone_name())
    for window in active:
        title = (window.phone_name() + " · " + window.state_label()).replace("&", "&&")
        if len(active) == 1:
            menu.addAction(title).setEnabled(False)
            add_phone_actions(menu, window, owner)
        else:
            add_phone_actions(menu.addMenu(title), window, owner)
    invitations = lock_monitor().pending or any(isinstance(w, Pairing) and (w.secret or w.phone) for w in QApplication.topLevelWidgets())
    if active or invitations or controls_paused():
        menu.addSeparator()
        paused = controls_paused()
        toggle = menu.addAction(label("恢复全部手机控制", "Resume all phone control") if paused else
                                label("暂停全部手机控制", "Pause all phone control"))
        toggle.setObjectName("phonePauseAll")
        toggle.setEnabled(lock_monitor().locked is False)
        toggle.triggered.connect(lambda: pause_phone_control(not paused))
        if active or invitations:
            menu.addAction(label("停止全部共享", "Stop all sharing"), stop_all_shares).setObjectName("phoneStopAll")
        menu.addSeparator()
    if len(active) != 1:
        menu.addAction(label("管理手机与共享设置…", "Manage phones and sharing…"),
                       lambda: show_pairing(owner))
    menu.addAction(label("配对新手机…", "Pair new phone…"),
                   lambda: show_pairing(owner, device=new_device_file()))
    paths = paired_files()
    if paths:
        devices = menu.addMenu(label("选择已配对手机", "Select paired phone"))
        for path in paths:
            title = saved_phone_label(path)
            current = next((w for w in active if w.device_file == path), None)
            if current:
                title += " · " + current.state_label()
            action = devices.addAction(title.replace("&", "&&"))
            action.triggered.connect(lambda _, chosen=path: show_pairing(owner, device=chosen))

    menu.addAction(label("共享状态总览…", "Sharing overview…"),
                   lambda: show_overview(owner)).setObjectName("phoneOverview")
    menu.addAction(label("共享操作记录…", "Sharing history…"),
                   lambda: show_share_history(owner)).setObjectName("phoneHistory")
    folder = pairing_file().parent
    if any(folder.glob("retire-*.json")):
        _, maintenance, _ = _relay_components()
        if maintenance:
            rows = list(maintenance.cleanup_rows(folder))
            cleanup = menu.addMenu(label(f"中继待处理（{len(rows)}）", f"Pending relay cleanup ({len(rows)})"))
            cleanup.setObjectName("phoneRelayCleanup")
            for row in rows:
                cleanup.addAction(row.replace("&", "&&")).setEnabled(False)
            cleanup.addSeparator()
            cleanup.addAction(label("自动重试间隔 1 分钟，需登录原 SSH 账户",
                                    "Retries every minute. Connect the original SSH account.")).setEnabled(False)
            cleanup.addAction(label("立即重试", "Retry now"), lambda: maintenance.start_cleanup(folder))
        else:
            menu.addAction(label("中继管理不可用，仍有待清理记录",
                                 "Relay management unavailable. Cleanup pending.")).setEnabled(False)
    notice = menu.addAction(label("手机操作时在状态栏提示", "Show phone activity in status bar"))
    notice.setObjectName("phoneInputNotice")
    notice.setCheckable(True)
    notice.setChecked(safety_store().value("showInputNotice", False, type=bool))
    notice.triggered.connect(lambda checked: safety_store().setValue("showInputNotice", checked))
    policy = menu.addMenu(label("电脑锁屏时", "When computer locks"))
    policy.setObjectName("phoneLockPolicy")
    monitor = lock_monitor()
    for mode, title in (("keep", label("保持共享", "Keep sharing")),
                        ("pause", label("暂停控制，解锁后恢复", "Pause control until unlocked")),
                        ("stop", label("停止全部共享", "Stop all sharing"))):
        action = policy.addAction(title)
        action.setObjectName("phoneLock_" + mode)
        action.setCheckable(True)
        action.setChecked(monitor.mode == mode)
        action.triggered.connect(lambda _, choice=mode: set_lock_policy(owner, choice))
    if monitor.locked is None and not monitor.pending:
        policy.addAction(label("无法判断锁屏状态，已按锁屏处理",
                               "Lock state unavailable. Treating as locked.")).setEnabled(False)


def popup_phone_menu(owner, point):
    menu = phone_menu(owner)
    menu.aboutToHide.connect(menu.deleteLater)
    menu.popup(owner.phone_btn.mapToGlobal(point))


def start_saved_shares(owner):
    if sip.isdeleted(owner) or getattr(owner, "_batch_closing", False):
        return
    folder = pairing_file().parent
    if any(folder.glob("retire-*.json")):
        _, maintenance, _ = _relay_components()
        if maintenance is not None:
            maintenance.start_cleanup(folder)
    for path in paired_files():
        if requires_review(path):
            continue
        try:
            record = json.loads(path.read_text())
            if not isinstance(record, dict) or record.get("autostart") is not True:
                continue
        except (OSError, ValueError):
            continue
        show_pairing(owner, quick_start=True, device=path, startup=True)


def show_pairing(owner, *, quick_start=False, device=None, startup=False):
    windows = [w for w in QApplication.topLevelWidgets() if isinstance(w, Pairing)
               and (w.isVisible() or w.approved or w.persistent)]
    if device is None and not startup:
        device = viewed_device_file()
        if device is not None:
            # If another share is open, keep the button in management mode.
            if quick_start and (windows or device != preferred_device_file(quick_start=True)):
                quick_start = False
        elif windows:
            device = next((w.device_file for w in windows if w.approved), windows[0].device_file)
    for window in windows:
        if window.device_file == device:
            if not startup:
                window.restore_window()
            return
    if quick_start:
        monitor = lock_monitor()
        monitor.begin()
        if monitor.pending:
            generation = monitor.generation

            def checked():
                if generation == monitor.generation and not sip.isdeleted(owner) and not getattr(owner, "_batch_closing", False):
                    show_pairing(owner, quick_start=True, device=device, startup=startup)
            monitor.ready.connect(checked, Qt.ConnectionType.SingleShotConnection)
            return
        if startup and lock_stops_sharing():
            return
    term = owner._current_active_terminal()
    if term is None or not term.isVisible():
        term = getattr(owner, "terminal", None)
    if term is not None and (sip.isdeleted(term) or not owner._owns_terminal(term)):
        term = None
    path = device or (preferred_device_file(quick_start=True) if quick_start else None)
    dialog = Pairing(owner, term, path)
    if quick_start and path and dialog.valid():
        dialog.open_saved(startup=startup)
        if dialog.persistent:
            dialog.hide_sharing()
            return
    if startup:
        owner.statusBar().showMessage(label("手机共享启动失败，请检查配对。", "Phone sharing failed. Check pairing."), 6000)
        dialog.reject()
        return
    dialog.restore_window()
