"""Relay settings for one remembered phone. Never store SSH credentials here."""
import hashlib
import json
import ssl

from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QGridLayout, QHBoxLayout,
                             QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget)

from mobile_relay import MAX_RELAYS, execute, overlay, relay_command


def byte_count(value):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.1f} {unit}"
        value /= 1024


def host_key(host):
    return hashlib.sha256(json.dumps(host.credential_key).encode()).hexdigest()


class RelayPage(QWidget):
    def __init__(self, dialog, label):
        super().__init__(dialog)
        self.dialog = dialog
        self.label = label
        self.hosts = []
        self.owner_panel = None
        self.busy = False
        column = QVBoxLayout(self)

        def note(text=""):
            widget = QLabel(text)
            widget.setWordWrap(True)
            widget.setTextFormat(Qt.TextFormat.PlainText)
            widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            column.addWidget(widget)
            return widget

        note(label("通过已登录的 SSH 部署到 Linux。仅转发这台手机的加密连接。",
                   "Use SSH to install on Linux. Only the specified phone may forward encrypted traffic."))
        self.routes = note()
        row = QHBoxLayout()
        self.host = QComboBox()
        self.host.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        row.addWidget(self.host, 1)
        column.addLayout(row)

        def button(text, slot):
            widget = QPushButton(text)
            widget.setAutoDefault(False)
            widget.clicked.connect(slot)
            return widget

        row.addWidget(button(label("刷新主机", "Reload hosts"), self.reload))
        row.addWidget(button(label("连接 SSH", "Connect SSH"), self.connect_host))
        self.host.currentIndexChanged.connect(self.select)
        self.phone = QLineEdit()
        self.phone.setMaxLength(45)
        self.phone.setPlaceholderText(label("手机的 Tailscale IP（不是电脑地址）", "Phone’s Tailscale IP, not the computer address"))
        column.addWidget(self.phone)
        self.boot = QCheckBox(label("开机启动（需要时启用此 Linux 账户的 linger）",
                                    "Start at boot (enable linger for this Linux user if needed)"))
        self.boot.setChecked(True)
        column.addWidget(self.boot)
        grid = QGridLayout()
        column.addLayout(grid)
        self.buttons = {}
        for index, (action, caption) in enumerate((
                ("check", label("测试连接", "Test connection")),
                ("install", label("安装 / 更新", "Install / Update")),
                ("status", label("状态与流量", "Status & traffic")),
                ("start", label("启动", "Start")), ("stop", label("停止", "Stop")),
                ("restart", label("重启", "Restart")), ("uninstall", label("卸载", "Uninstall")))):
            widget = button(caption, lambda _, key=action: self.run(key))
            self.buttons[action] = widget
            grid.addWidget(widget, index // 3, index % 3)
        self.result = note()
        self.refresh_timer = QTimer(self, interval=1200)
        self.refresh_timer.timeout.connect(self.poll_connection)
        column.addStretch()

    def showEvent(self, event):
        super().showEvent(event)
        if not self.busy:
            self.reload()

    def reload(self):
        dialog = self.dialog
        owner = dialog.parent()
        if hasattr(owner, "_ensure_remote_panel"):
            self.owner_panel = owner._ensure_remote_panel()
        known = {}
        if self.owner_panel:
            for host in (*self.owner_panel._hosts, *self.owner_panel._extra_hosts):
                known[host.credential_key] = (host, None)
        for window in QApplication.topLevelWidgets():
            panel = getattr(window, "remote_panel", None)
            session = getattr(panel, "_session", None)
            if session and not sip.isdeleted(session) and session.is_alive():
                host = session.host_config
                known[host.credential_key] = (host, session)
        previous = self.host.currentData()
        typed, boot = self.phone.text(), self.boot.isChecked()
        self.hosts = sorted(known.values(), key=lambda pair: (pair[1] is None, pair[0].alias))
        self.host.blockSignals(True)
        self.host.clear()
        for host, session in self.hosts:
            self.host.addItem(("● " if session else "") + host.alias + " · " + host.hostname, host.credential_key)
        for i, (host, _) in enumerate(self.hosts):
            if host.credential_key == previous:
                self.host.setCurrentIndex(i)
        self.host.blockSignals(False)
        self.select()
        if previous and previous == self.host.currentData() and typed:
            self.phone.setText(typed)
            self.boot.setChecked(boot)

    def update_routes(self):
        dialog = self.dialog
        label = self.label
        port = dialog.server.serverPort() or getattr(dialog, "saved_port", 0)
        prefix = f"TCP {port} · " if port else ""
        self.routes.setText(prefix + label("已配置：", "Configured: ") + (", ".join(
            item["host"] + ("" if item.get("enabled") else label("（停用）", " (disabled)"))
            for item in dialog.relay_routes) or "—"))

    def select(self):
        dialog = self.dialog
        label = self.label
        self.update_routes()
        self.phone.clear()
        self.boot.setChecked(True)
        self.result.setText(label("先记住手机并通过 Tailscale 共享。安装前请核对手机 IP。",
                                  "Remember the phone and share over Tailscale. Verify its IP before installing."))
        if not self.hosts:
            self.result.setText(label("请先在远程文件管理器中添加 Linux 主机。",
                                      "Add a Linux host in Remote Explorer first."))
            return
        host, _ = self.hosts[self.host.currentIndex()]
        route = next((item for item in dialog.relay_routes if item.get("ssh") == host_key(host)), None)
        peer = dialog.tailscale_peer()
        if route:
            self.phone.setText(route["phone"])
            self.boot.setChecked(route.get("boot", True))
        elif dialog.relay_routes:
            self.phone.setText(dialog.relay_routes[0]["phone"])
        elif peer and peer != host.hostname:
            self.phone.setText(peer)

    def poll_connection(self):
        if not self.isVisible() or self.busy or self.host.currentData() != self.awaiting or sip.isdeleted(self.owner_panel):
            self.refresh_timer.stop()
            return
        session = self.owner_panel._session
        if session and not sip.isdeleted(session) and session.is_alive() and session.host_config.credential_key == self.awaiting:
            self.refresh_timer.stop()
            self.reload()
            self.result.setText(self.label("SSH 已连接。", "SSH connected."))
        else:
            self.polls -= 1
            if self.polls <= 0:
                self.refresh_timer.stop()
                self.result.setText(self.label("未确认登录，请检查远程文件管理器。", "Check sign-in in Remote Explorer."))

    def connect_host(self):
        if not self.hosts or not self.owner_panel or sip.isdeleted(self.owner_panel):
            return
        host, session = self.hosts[self.host.currentIndex()]
        if session and not sip.isdeleted(session) and session.is_alive():
            self.result.setText(self.label("SSH 已连接。", "SSH connected."))
            return
        panel = self.owner_panel
        if panel._session and panel._session.host_config.credential_key != host.credential_key:
            self.result.setText(self.label("为保留当前 SSH 会话，请在另一个窗口连接该主机，再刷新主机。",
                                           "Connect in another window, then reload hosts to keep the current SSH session."))
            return
        panel._connect_to(host)
        self.awaiting, self.polls = host.credential_key, 60
        self.refresh_timer.start()
        self.result.setText(self.label("正在通过远程文件管理器连接…",
                                       "Connecting in Remote Explorer…"))

    def run(self, action):
        if self.busy:
            return
        dialog = self.dialog
        label = self.label
        if not self.hosts or not dialog.settings_hash:
            self.result.setText(label("需要已记住的手机和 SSH 主机。", "A remembered phone and SSH host are required."))
            return
        host, session = self.hosts[self.host.currentIndex()]
        if not session or sip.isdeleted(session) or not session.is_alive():
            self.reload()
            if not self.hosts or self.host.currentData() != host.credential_key:
                return
            session = self.hosts[self.host.currentIndex()][1]
            if not session:
                self.connect_host()
                return
        try:
            record = json.loads(dialog.device_file.read_text())
            if record["hash"] != dialog.settings_hash:
                raise ValueError("Pairing changed")
            saved = next((r for r in dialog.relay_routes if r.get("ssh") == host_key(host)), None)
            addr = record["host"] if not saved or action in ("install", "check") else saved["desktop"]
            port = record["port"]
            if action in ("check", "install") and not (dialog.persistent and dialog.server.isListening()):
                raise ValueError(label("请先启动已配对手机的共享。", "Start sharing with the paired phone first."))
            phone = overlay(self.phone.text().strip())
            if action != "status" and (not phone or not overlay(addr) or (":" in addr) != (":" in phone) or phone == addr):
                raise ValueError(label("请使用与电脑同一 IP 版本的手机 Tailscale 地址。",
                                       "Enter the phone’s Tailscale IP in the same address family as the desktop."))
            boot = self.boot.isChecked()
            pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(record["cert"])).hexdigest()
            command = relay_command(action, addr, port, phone, pin, boot)
            if action == "install" and len(dialog.relay_routes) >= MAX_RELAYS and not any(
                    r.get("ssh") == host_key(host) for r in dialog.relay_routes):
                raise ValueError(label("请先卸载一个中继。", "Uninstall a relay first."))
            if action in ("install", "uninstall", "restart", "stop"):
                detail = f"{host.alias} ({host.hostname})\n{phone} → {addr} · TCP {port}"
                if action == "install" and boot:
                    detail += label("\n允许此 Linux 用户退出登录后继续运行用户服务。",
                                    "\nAllow this Linux user’s services to run after logout.")
                detail += label("\n操作可能中断使用该中继的连接。", "\nThis can interrupt connections using this relay.")
                if QMessageBox.question(self, self.buttons[action].text(), detail,
                                        defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                    return
            future = session.submit(execute, session, command)
        except Exception as exc:
            self.result.setText(str(exc))
            return
        self.busy = True
        self.setEnabled(False)
        self.result.setText(label("正在检查 Linux 服务…", "Checking Linux service…"))
        timer = QTimer(self)
        expected = dialog.settings_hash

        def finish():
            if not future.done():
                return
            timer.stop()
            timer.deleteLater()
            self.busy = False
            self.setEnabled(True)
            try:
                result = future.result()
                if expected != dialog.settings_hash:
                    raise ValueError("Pairing changed")
                self.apply(action, host, addr, phone, boot, result)
            except Exception as exc:
                self.result.setText(label("未能确认操作结果，请检查服务状态。", "Check service status. ") + str(exc)[:350])

        timer.timeout.connect(finish)
        timer.start(120)

    def apply(self, action, ssh_host, desktop, phone, boot, result):
        dialog = self.dialog
        label = self.label
        if action in ("install", "uninstall", "start", "stop", "restart"):
            host = result.get("listen")
            key = host_key(ssh_host)
            if result["installed"] and (not overlay(host) or result["phone"] != phone or
                                        host in (phone, desktop) or (":" in host) != (":" in desktop)):
                raise ValueError("Unexpected relay identity")
            routes = [r for r in dialog.relay_routes if r.get("ssh") != key and r["host"] != host]
            if result["installed"]:
                routes.append(dict(alias=ssh_host.alias, ssh=key, host=host, phone=phone, desktop=desktop,
                                   enabled=result["state"] == "active", boot=result["enabled"]))
            if len(routes) > MAX_RELAYS:
                raise ValueError("Too many relays")
            dialog.set_relay_routes(routes)
            self.select()
        lines = []
        if "ms" in result:
            lines.append(label("中继到电脑 TLS 握手", "Relay to desktop TLS handshake") + f" · {result['ms']} ms")
        if result["installed"]:
            stats = result.get("stats")
            state = result["state"]
            lines.append(f"{result['listen']} · {state} · {result['phone']}")
            if stats:
                lines.append(label("本次启动", "Since start") + f" · {stats['active']} " +
                             label("连接", "active") + f" · ↑ {byte_count(stats['up'])} ↓ {byte_count(stats['down'])}")
                lines.append(label("累计连接 / 转发失败", "Connections / failures") +
                             f" · {stats['connections']} / {stats['failures']}")
            if result["enabled"] and not result["linger"]:
                lines.append(label("开机启动还需在 Linux 上执行", "To finish boot setup on Linux run") +
                             ' sudo loginctl enable-linger "$USER"')
            elif result["enabled"]:
                lines.append(label("已启用开机启动", "Starts at boot"))
        else:
            lines.append(label("未安装", "Not installed"))
        self.result.setText("\n".join(lines))
