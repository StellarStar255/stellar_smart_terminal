"""Relay settings for one remembered phone. Never store SSH credentials here."""
import json
import time

from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QGridLayout, QHBoxLayout,
                             QDialog, QDialogButtonBox, QListWidget, QListWidgetItem, QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget)

from mobile_relay import MAX_RELAYS, RELAY_VERSION, execute, overlay, relay_command
from relay_maintenance import fingerprint, host_key, track_install


def byte_count(value):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.1f} {unit}"
        value /= 1024


def timestamp(value):
    if type(value) is int and 0 < value < 32503680000:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))
    return "—"


def failure_text(event, label):
    stage = {"connect": label("连接电脑", "Connect to desktop"),
             "up": label("手机 → 电脑", "Phone → desktop"),
             "down": label("电脑 → 手机", "Desktop → phone")}
    code = {"timeout": label("超时", "Timeout"), "reset": label("连接中断", "Connection reset"),
            "refused": label("拒绝连接", "Connection refused"), "network": label("网络错误", "Network error")}
    return " · ".join((timestamp(event.get("at")), stage.get(event.get("stage"), "—"),
                       code.get(event.get("code"), "—")))


def health_lines(result, label):
    lines = [label("Linux 主机已响应", "Linux host responded")]
    issue = result.get("targetIssue")
    if issue == "tls":
        lines.append(label("电脑 TLS 校验失败，请核对配对和证书。", "Desktop TLS failed. Check pairing and certificate."))
    elif issue == "refused":
        lines.append(label("电脑拒绝连接，请检查共享是否开启和端口。", "Desktop refused the connection. Check sharing and port."))
    elif issue == "timeout":
        lines.append(label("中继连接电脑超时，请检查电脑是否在线和端口权限。",
                           "Relay timed out reaching desktop. Check availability and port access."))
    elif issue:
        lines.append(label("中继无法连接电脑，请检查两端 Tailscale 和端口权限。",
                           "Relay cannot reach desktop. Check Tailscale and port access."))
    elif "ms" in result:
        lines.append(label("中继到电脑 TLS 握手", "Relay to desktop TLS handshake") + f" · {result['ms']} ms")
    if result.get("installed") and result.get("state") != "active" and not result.get("issue"):
        lines.append(label("中继端口未监听，请检查服务状态或启动中继。",
                           "Relay listener inactive. Check the service or start the relay."))
    return lines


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
        self.reuse = QCheckBox(label("同一手机再次配对时自动复用（需 SSH 在线）",
                                      "Reuse for the same phone after pairing again (requires SSH)"))
        self.reuse.setChecked(True)
        column.addWidget(self.reuse)
        self.upgrade_hint = note(label("检测到旧版中继，请在空闲时点「安装 / 更新」。",
                                       "Older relay detected. Install / Update when idle."))
        self.upgrade_hint.hide()
        grid = QGridLayout()
        column.addLayout(grid)
        self.buttons = {}
        for index, (action, caption) in enumerate((
                ("check", label("测试连接", "Test connection")),
                ("install", label("安装 / 更新", "Install / Update")),
                ("status", label("状态与流量", "Status & traffic")),
                ("start", label("启动", "Start")), ("stop", label("停止", "Stop")),
                ("restart", label("重启", "Restart")),
                ("inventory", label("检查 / 清理", "Review / Clean up")), ("uninstall", label("卸载", "Uninstall")))):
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
        typed, boot, reuse = self.phone.text(), self.boot.isChecked(), self.reuse.isChecked()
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
            self.reuse.setChecked(reuse)

    def update_routes(self):
        dialog = self.dialog
        label = self.label
        port = dialog.server.serverPort() or getattr(dialog, "saved_port", 0)
        prefix = f"TCP {port} · " if port else ""
        pending = sum(1 for _ in dialog.device_file.parent.glob("retire-*.json"))
        if pending:
            prefix += label(f"待清理 {pending} · ", f"Pending cleanup {pending} · ")
        self.routes.setText(prefix + label("已配置：", "Configured: ") + (", ".join(
            item["host"] + ("" if item.get("enabled") else label("（停用）", " (disabled)"))
            for item in dialog.relay_routes) or "—"))

    def select(self):
        dialog = self.dialog
        label = self.label
        self.update_routes()
        self.phone.clear()
        self.reuse.setChecked(True)
        self.boot.setChecked(True)
        self.result.setText(label("先记住手机并通过 Tailscale 共享。安装前请核对手机 IP。",
                                  "Remember the phone and share over Tailscale. Verify its IP before installing."))
        self.upgrade_hint.hide()
        if not self.hosts:
            self.result.setText(label("请先在远程文件管理器中添加 Linux 主机。",
                                      "Add a Linux host in Remote Explorer first."))
            return
        host, _ = self.hosts[self.host.currentIndex()]
        route = next((item for item in dialog.relay_routes if item.get("ssh") == host_key(host)), None)
        peer = dialog.tailscale_peer()
        if route:
            self.upgrade_hint.setVisible(route.get("version", 1) < RELAY_VERSION)
            self.phone.setText(route["phone"])
            self.boot.setChecked(route.get("boot", True))
            self.reuse.setChecked(route.get("reuse", True))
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
                self.result.setText(self.label("未能确认 Linux 主机在线，请检查网络和 SSH 登录。", "Cannot confirm host availability. Check network and SSH sign-in."))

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
        if not self.hosts or (not dialog.settings_hash and action != "inventory"):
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
        if action == "inventory":
            self.review(session)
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
            pin = fingerprint(record)
            command = relay_command(action, addr, port, phone, pin, boot)
            if action == "install" and len(dialog.relay_routes) >= MAX_RELAYS and not any(
                    r.get("ssh") == host_key(host) for r in dialog.relay_routes):
                raise ValueError(label("请先卸载一个中继。", "Uninstall a relay first."))
            if action in ("install", "uninstall", "restart", "stop"):
                detail = f"{host.alias} ({host.hostname})\n{phone} → {addr} · TCP {port}"
                if action == "install" and self.reuse.isChecked():
                    detail += label("\n允许同一手机和电脑后续配对自动添加端口。", "\nAllow future pairings of these devices to add ports.")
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
        # A completed install still needs retirement if the pairing window was closed.
        timer = QTimer(QApplication.instance())
        expected = dialog.settings_hash
        installed = None
        if action == "install":
            installed = track_install(dialog.device_file, record, dict(ssh=host_key(host), alias=host.alias,
                                      version=RELAY_VERSION, phone=phone, desktop=addr))

        def finish():
            if not future.done():
                return
            timer.stop()
            timer.deleteLater()
            if installed:
                installed()
            if sip.isdeleted(self) or sip.isdeleted(dialog):
                return
            self.busy = False
            self.setEnabled(True)
            try:
                result = future.result()
                if expected != dialog.settings_hash:
                    raise ValueError("Pairing changed")
                self.apply(action, host, addr, phone, boot, result)
            except Exception as exc:
                if sip.isdeleted(session) or not session.is_alive():
                    self.result.setText(label("SSH 已断开，无法确认中继状态。请重连后检查。",
                                              "SSH disconnected. Reconnect to check relay status."))
                else:
                    self.result.setText(label("未能确认操作结果，请检查服务状态。", "Check service status. ") + str(exc)[:350])

        timer.timeout.connect(finish)
        timer.start(120)

    def apply(self, action, ssh_host, desktop, phone, boot, result, inherited=None):
        dialog = self.dialog
        label = self.label
        if action in ("install", "uninstall", "start", "stop", "restart"):
            host = result.get("listen")
            key = ssh_host if inherited else host_key(ssh_host)
            prior = inherited or next((r for r in dialog.relay_routes if r.get("ssh") == key), {})
            if result["installed"] and (not overlay(host) or result["phone"] != phone or
                                        host in (phone, desktop) or (":" in host) != (":" in desktop)):
                raise ValueError("Unexpected relay identity")
            routes = [r for r in dialog.relay_routes if r.get("ssh") != key and r["host"] != host]
            if result["installed"]:
                reuse = (self.reuse.isChecked() if action == "install" and not inherited else prior.get("reuse", False))
                routes.append(dict(alias=inherited["alias"] if inherited else ssh_host.alias, ssh=key,
                                   version=result.get("version", 1), binding=result.get("binding"),
                                   reuse=bool(reuse and result.get("binding")), host=host, phone=phone, desktop=desktop,
                                   enabled=result["state"] == "active", boot=result["enabled"]))
            if len(routes) > MAX_RELAYS:
                raise ValueError("Too many relays")
            blocked = True if action == "uninstall" else False if action == "install" else None
            dialog.set_relay_routes(routes, opt_out=blocked, ssh_key=key)
            if not inherited:
                self.select()
        lines = health_lines(result, label) if action in ("check", "status", "install") else []
        if result["installed"]:
            version = result.get("version", 1)
            self.upgrade_hint.setVisible(version < RELAY_VERSION)
            lines.append(f"Stellar Relay v{version}")
            stats = result.get("stats")
            state = result["state"]
            lines.append(f"{result['listen']} · {state} · {result['phone']}")
            if result.get("issue") == "bind":
                lines.append(label("监听失败，正在重试。请检查地址和端口占用。",
                                   "Retrying listener. Check the address and port availability."))
            if stats:
                lines.append(label("本次启动", "Since start") + f" · {stats['active']} " +
                             label("连接", "active") + f" · ↑ {byte_count(stats['up'])} ↓ {byte_count(stats['down'])}")
                lines.append(label("累计连接 / 转发失败", "Connections / failures") +
                             f" · {stats['connections']} / {stats['failures']}")
                if isinstance(stats.get("lastFailure"), dict):
                    lines.append(label("最近失败", "Last failure") + " · " + failure_text(stats["lastFailure"], label))
                hops = stats.get("hops")
                if isinstance(hops, list) and len(hops) == 2:
                    lines.append(label("手机 ↔ 中继 ↔ 电脑", "Phone ↔ Relay ↔ Desktop") +
                                 f" · {hops[0]} ms / {hops[1]} ms")
            if action == "install" and not result.get("binding"):
                lines.append(label("未能核对设备身份，未启用自动复用。", "Node identities unavailable. Automatic reuse is off."))
            if result["enabled"] and not result["linger"]:
                lines.append(label("开机启动还需在 Linux 上执行", "To finish boot setup on Linux run") +
                             ' sudo loginctl enable-linger "$USER"')
            elif result["enabled"]:
                lines.append(label("已启用开机启动", "Starts at boot"))
        else:
            lines.append(label("未安装", "Not installed"))
        self.result.setText("\n".join(lines))

    def review(self, session):
        from mobile_terminal import paired_files
        from relay_maintenance import dispatch
        label = self.label
        key = host_key(session.host_config)
        self.busy = True
        self.setEnabled(False)
        self.result.setText(label("正在检查中继…", "Checking listeners…"))

        def done(result):
            if sip.isdeleted(self):
                return
            self.busy = False
            self.setEnabled(True)
            if not result or not result.get("routes"):
                self.result.setText(label("未找到中继或 SSH 检查失败。", "No listeners found or SSH unavailable."))
                return
            local = set()
            for path in paired_files():
                try:
                    local.add(json.loads(path.read_text())["port"])
                except (OSError, ValueError, KeyError, TypeError):
                    self.result.setText(label("无法核对本地配对，已取消清理。", "Could not verify saved pairings."))
                    return
            box = QDialog(self)
            box.setWindowTitle(label("检查 / 清理", "Review / Clean up"))
            layout = QVBoxLayout(box)
            layout.addWidget(QLabel(label("其他配置目录或电脑仍可能使用空闲端口。只勾选确定已废弃的项。",
                                         "Idle ports may belong to another profile or desktop. Select only retired entries.")))
            listing = QListWidget()
            layout.addWidget(listing)
            for row in result["routes"]:
                active = row["active"]
                protected = row["port"] in local or active
                status = label("使用中", "In use") if active else (
                    label("本地配对", "Saved here") if protected else label("未匹配 · 请核对", "Unmatched · verify"))
                item = QListWidgetItem(f"v{row['version']}   TCP {row['port']}   {row['phone']} → {row['desktop']}   {status}", listing)
                if row.get("lastConnection"):
                    item.setText(item.text() + " · " + label("最近连接", "Last connection") +
                                 " " + timestamp(row["lastConnection"]))
                if not protected:
                    item.setCheckState(Qt.CheckState.Unchecked)
                item.setData(Qt.ItemDataRole.UserRole, row)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
            buttons.addButton(label("清理勾选项", "Remove selected"), QDialogButtonBox.ButtonRole.AcceptRole)
            buttons.accepted.connect(box.accept)
            buttons.rejected.connect(box.reject)
            layout.addWidget(buttons)
            box.resize(790, 300)
            box.finished.connect(box.deleteLater)
            if not box.exec():
                return
            selected = [listing.item(i).data(Qt.ItemDataRole.UserRole) for i in range(listing.count())
                        if listing.item(i).checkState() == Qt.CheckState.Checked]
            if not selected:
                return
            ports = ", ".join(str(r["port"]) for r in selected)
            if QMessageBox.question(self, box.windowTitle(), label("卸载这些端口？", "Remove these ports? ") + ports,
                                    defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            self.busy = True
            self.setEnabled(False)
            failed = []

            def process(remaining):
                if sip.isdeleted(self):
                    return
                if not remaining:
                    self.busy = False
                    self.setEnabled(True)
                    self.result.setText((label("未清理：", "Skipped: ") + ", ".join(failed)) if failed
                                        else label("已清理勾选项。", "Selected listeners removed."))
                    return
                item = remaining[0]
                def completed(reply):
                    if not reply or reply.get("installed") is not False:
                        failed.append(str(item["port"]))
                    process(remaining[1:])
                dispatch(key, relay_command("cleanup", item["desktop"], item["port"], item["phone"],
                                            item.get("pin", "")), completed)
            process(selected)
        dispatch(key, relay_command("inventory", None, None), done)
