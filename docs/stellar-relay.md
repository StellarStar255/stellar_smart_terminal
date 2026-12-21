# Stellar Relay

[中文说明](#中文说明)

Stellar Relay forwards a remembered iPhone’s encrypted Smart Terminal connection through a Linux host on your Tailscale network. Try it if both legs to that host are faster than the phone’s usual path. The original address can itself go through DERP. Relay speed depends on the network.

## Setup

1. Use desktop and iPhone builds with relay support. Share over Tailscale, remember the phone, and leave sharing on. The Linux host needs Tailscale with a local interface, SSH, /usr/bin/python3 (3.10 or later) and a working systemd user manager. The service uses the Python standard library on x86-64 and ARM64. No public port forwarding is needed.
2. On macOS, Windows or Linux, connect to the trusted Linux account in Remote Explorer. In **Phone sharing → Relays**, choose that SSH host and verify the phone’s Tailscale IP. If you already connect through a proxy, enter the phone’s own address manually. Use the same IP family on all three devices. Allow phone → relay and relay → desktop TCP on the sharing port.
3. Choose **Test connection** to check the relay’s connection to the paired desktop and verify its certificate. Choose **Install / Update** and confirm the addresses. With **Start at boot**, the installer also requests linger for the Linux account. This keeps its user services running after logout. If denied, follow the prompt on Linux and recheck **Status & traffic**. Changing the checkbox takes effect on Install / Update.
4. Let the phone receive a screen update from the paired desktop. Repeat with up to three Linux hosts. In the phone’s connection diagnostics use **中继与线路 → 重新测速** to measure pinned handshakes. Automatic mode races routes on reconnect. A manual selection stays pinned, even offline. Choose **自动选择** to restore fallback.

## Operation and removal

SSH manages the service. You can close SSH after installation if linger is enabled. The relay listens on its Tailscale address, accepts the configured source IP and forwards to one fixed desktop endpoint. Pairing, certificate verification and terminal permissions remain on the endpoints. Traffic totals cover the current process and include probes. Start, stop or restart from Relays. Stop leaves the boot setting intact. Failed upgrades attempt to restore the previous installation.

Uninstall before revoking pairing or changing addresses. If the desktop is unavailable, sign in to the same Linux account, replace PORT with the numeric sharing port, and run the commands below. Uninstall leaves account-wide linger unchanged.

```sh
systemctl --user status stellar-relay-PORT.service
python3 -I ~/.local/share/stellar-relay/PORT/server.py uninstall
```

## 中文说明

适合手机和电脑各自到一台 Linux 主机都很快、彼此连接却很慢的情况。电脑原地址也可能经由 DERP。请比较实际耗时。

1. 电脑和 iPhone 使用支持中继的版本。电脑选择 Tailscale 地址共享并记住手机，保持共享开启。Linux 需要 Tailscale 网络接口、SSH、系统自带的 Python 3.10 以上版本（含 3.10）和可用的 systemd 用户服务。无需公网端口映射。
2. 在 macOS、Windows 或 Linux 的远程文件管理器中连接可信的 Linux 账户。打开「手机共享 → 中继」，选中该主机。核对手机自己的 Tailscale IP，经其他代理连接时请手填。三端都用 IPv4 或都用 IPv6。手机到中继、中继到电脑都需要允许共享端口的 TCP 连接。
3. 点击「测试连接」核对中继到电脑的证书和握手时间。确认地址后点「安装 / 更新」。勾选「开机启动」会尝试开启该 Linux 账户的 linger，影响该账户的所有用户服务。若权限不足，在 Linux 本机按提示执行命令，再查「状态与流量」。更改勾选后需要再次安装 / 更新。
4. 已连接的 iPhone 收到共享画面更新后会保存线路。每台配对电脑最多配置三个中继。到「连接诊断 → 中继与线路」点「重新测速」，比较加密握手耗时。自动模式在重连时选择先通过证书验证的线路。网络变化或响应慢时会复测，正在输入或等待发送确认时不会主动换线。手动固定线路失效时，切回「自动选择」即可恢复回退。
5. 中继只监听 Tailscale 地址，按手机来源 IP 限制转发。手机继续校验电脑证书，电脑继续控制配对和输入权限。流量从本次服务启动起统计，含测速连接。停止不会取消开机启动。升级失败会尝试回滚。撤销配对或更换地址前，请先卸载。若已撤销，用原 Linux 账户运行上方命令，将 PORT 换成数字共享端口。卸载保留账户级 linger 设置。
