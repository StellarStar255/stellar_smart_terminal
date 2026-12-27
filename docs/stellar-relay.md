# Stellar Relay

[中文说明](#中文说明)

Stellar Relay forwards a remembered iPhone’s encrypted Smart Terminal connection through a Linux host on your Tailscale network. Try it if both legs to that host are faster than the phone’s usual path. The original address can itself go through DERP. Relay speed depends on the network.

## Setup

1. Use desktop and iPhone builds with relay support. Share over Tailscale, remember the phone, and leave sharing on. The Linux host needs Tailscale with a local interface, SSH, /usr/bin/python3 (3.10 or later), the ss utility (iproute2) and a working systemd user manager. The service uses the Python standard library on x86-64 and ARM64. No public port forwarding is needed.
2. On macOS, Windows or Linux, connect to the trusted Linux account in Remote Explorer. In **Phone sharing → Relays**, choose that SSH host and verify the phone’s Tailscale IP. If you already connect through a proxy, enter the phone’s own address manually. Use the same IP family on all three devices. Allow phone → relay and relay → desktop TCP on the sharing port.
3. Choose **Test connection** to check the relay’s connection to the paired desktop and verify its certificate. The check reports the listener and the desktop connection separately. If SSH is unavailable, verify host connectivity and sign-in first. Choose **Install / Update** and confirm the addresses. With **Start at boot**, the installer also requests linger for the Linux account. This keeps its user services running after logout. If denied, follow the prompt on Linux and recheck **Status & traffic**. Changing the checkbox takes effect on Install / Update.
4. Let the phone receive a screen update from the paired desktop. Repeat with up to three Linux hosts. In the phone’s connection diagnostics use **中继与线路 → 重新测速** to measure pinned handshakes. Automatic mode probes routes in parallel. If a relay connects first, the phone gives the original desktop address up to 200 ms more to respond. Healthy desktop connections stay in use. Slow relay heartbeats trigger a fresh check before switching back. A manual selection stays pinned, even offline. While disconnected, choose **仅本次自动选路** to try the other verified routes once. The next reconnect still uses your pinned route. Choose **自动选择** for ongoing automatic selection.

## Reuse, routing and recovery

**Reuse for the same phone** applies to future remembered pairings in this desktop profile. Leave a previously authorized pairing enabled and connected to its SSH account when adding another. The relay verifies stable Tailscale identities for the desktop, phone and Linux host and checks the desktop certificate. This works across IPv4 and IPv6. A different profile, another phone or an unavailable identity needs a separate setup. To disable reuse for a pairing, clear the checkbox and apply Install / Update. Remove old authorizations you no longer need.

Tap the latency on the iPhone to see recent heartbeat RTT, variability, missed responses and handshake times. When SSH is available the desktop can also report the two TCP round trips sampled on Linux. They are smoothed estimates taken at different times. The desktop labels the original path using a recent Tailscale probe when available. The original path may use DERP, a peer relay or a direct link.

Automatic mode remembers a successful route per computer and network type, checks alternatives after sustained delays or network changes and avoids switching during input or an uncertain submission. On constrained networks and in Low Power Mode it spaces out probes and requests less frequent screen updates. During brief reconnects the previous frame may remain read-only for up to six seconds. Check the terminal before retrying an unconfirmed command.

Busy sessions defer automatic tests. The route picker shows why a switch was made or skipped. The phone keeps the current connection while verifying the new WebSocket and desktop certificate. Updated desktops also verify the pairing and current session before accepting a handover. A failed preflight leaves the current route and manual preference unchanged. The phone saves a new manual preference only after receiving the first terminal frame. If the handover loses transport before then, the phone tries the previous route once. Recovery still depends on network availability.

## Operation and removal

Version 2 runs one systemd user service for up to 64 independent ports per Linux account. Each port accepts only the configured phone address and forwards encrypted bytes to its fixed desktop endpoint. SSH is used for management and sampling. Forwarding continues without an SSH connection if linger is enabled. Select an idle v1 port and use Install / Update to migrate it. A shared process update may require all listeners to be idle. A failed upgrade attempts to restore the previous installation. Start, stop and restart apply to the selected listener. Stop leaves its boot preference intact. Traffic totals include probes and reset when a listener restarts.

After updating an idle service with **Install / Update**, **Status & traffic** reports the latest forwarding failure with time, direction and cause. The service retries occupied ports and isolates invalid entries. If the entire file cannot be read, forwarding stops until the configuration is readable again. Traffic counters can lag by eight seconds.

Revoking a v2 pairing on the desktop queues removal for the next authenticated SSH connection. Revoking on the phone alone does not remove a server. **Review / Clean up** protects active connections and locally recorded ports. An unmatched listener might belong to another desktop or profile. Select it only after verifying it is retired. Legacy ports need manual removal. Linger is left intact.

For local recovery sign in as the same Linux user. Replace PORT with the numeric port. Use the uninstall command only for the listener you want to remove.

```sh
# Shared service (v2)
systemctl --user status stellar-relay.service
python3 -I ~/.local/share/stellar-relay/shared/server.py uninstall PORT

# Legacy single-port service (v1)
systemctl --user status stellar-relay-PORT.service
python3 -I ~/.local/share/stellar-relay/PORT/server.py uninstall
```

## Running from source without relay management

The desktop can start without the optional `mobile_relay.py` module. If you don't need relay management, run this once from the repository root. Skip this step if you already use sparse checkout because `set` replaces existing patterns.

```sh
git sparse-checkout set --no-cone '/*' '!/mobile_relay.py'
```

This affects only the current worktree. Git no longer reports the file as deleted and normally leaves it out during pulls. Git still downloads the underlying objects, so check that your organization permits this.

Restore the full checkout before managing relays, building the app, or running the full test suite.

```sh
git sparse-checkout disable
```

## 中文说明

适合手机和电脑各自到一台 Linux 主机都很快、彼此连接却很慢的情况。电脑原地址也可能经由 DERP。请比较实际耗时。

1. 电脑和 iPhone 使用支持中继的版本。电脑选择 Tailscale 地址共享并记住手机，保持共享开启。Linux 需要 Tailscale 网络接口、SSH、系统自带的 Python 3.10 以上版本（含 3.10）、ss（iproute2）和可用的 systemd 用户服务。无需公网端口映射。
2. 在 macOS、Windows 或 Linux 的远程文件管理器中连接可信的 Linux 账户。打开「手机共享 → 中继」，选中该主机。核对手机自己的 Tailscale IP，经其他代理连接时请手填。三端都用 IPv4 或都用 IPv6。手机到中继、中继到电脑都需要允许共享端口的 TCP 连接。
3. 点击「测试连接」核对中继到电脑的证书和握手时间。测试结果分别显示中继监听状态和到电脑的连接情况。若 SSH 无法连接，请先核对主机网络与登录状态。确认地址后点「安装 / 更新」。勾选「开机启动」会尝试开启该 Linux 账户的 linger，影响该账户的所有用户服务。若权限不足，在 Linux 本机按提示执行命令，再查「状态与流量」。更改勾选后需要再次安装 / 更新。
4. 已连接的 iPhone 收到共享画面更新后会保存线路。每台配对电脑最多配置三个中继。到「连接诊断 → 中继与线路」点「重新测速」，比较加密握手耗时。自动模式在重连时并行验证线路。若中继先通过验证，最多再等 200 毫秒，优先使用电脑原地址。电脑原地址响应正常时保持连接。中继心跳达到一秒或连续两次较慢时，会加快复测，验证电脑原地址可用后再尝试切回。网络变化或响应慢时会复测，正在输入或等待发送确认时不会主动换线。手动固定线路失效时，断线页可点「仅本次自动选路」，下次重连仍使用原固定线路。要持续自动选路，在连接诊断中改为「自动选择」。
5. 点击手机顶部延迟，查看最近 24 次心跳、波动和超时。手机按电脑和网络类型记住较快线路。在低电量或低数据模式下减少自动测速，并请求电脑降低画面刷新频率。短暂重连时最多保留 6 秒只读画面，结果不确定的命令请核实后再决定是否重试。
6. 勾选「同一手机再次配对时自动复用」后，同一桌面配置目录中需要保留一份已授权且启用的配对。新配对记住手机并连上后，桌面通过已登录的 SSH 核对手机、电脑和中继的 Tailscale 节点身份及电脑证书，匹配时自动添加新端口，支持 IPv4 和 IPv6 互换。不同配置目录、不同手机或节点身份无法核实时需单独设置。取消勾选后要再点「安装 / 更新」使其生效。
7. 新版 Linux 服务每个账户共用一个进程，最多管理 64 个独立端口。每条线路仅允许指定手机地址连接固定电脑端口，转发加密流量。SSH 用于管理和采样，启用 linger 后退出 SSH 仍可转发。SSH 可用时，手机还会显示 Linux 采样的两段 TCP 平滑往返时间，采样时刻不同，不能直接相加当作应用延迟。
8. 各端口可分别启停和重启，停止保留开机设置。流量包括探测连接，在监听器重启后重新统计。旧版端口空闲时点「安装 / 更新」迁移。共享进程升级可能需要全部线路空闲，失败时尝试回滚。
9. 桌面端撤销配对会排队清理新版端口，SSH 恢复登录后重试。仅在手机删除配对不会卸载 Linux 服务。旧版可在「检查 / 清理」中手动移除。清理列表保护活动连接和本地配对，未匹配的端口可能属于其他配置目录或其他电脑。确认废弃后再勾选。独立卸载时用原 Linux 账户执行上方对应版本的命令，将 PORT 替换为数字端口。卸载保留账户级 linger 设置。

10. 自动测速遇到输入繁忙时会延后，手机显示切换或保留线路的原因。切换前保留原连接，先核对新线路的电脑证书。新版桌面还会验证配对和当前会话。预检失败会保留原连接和原线路偏好。手动切换收到第一帧画面后才保存新偏好。交接期间连接中断时会尝试重连一次原线路，能否恢复取决于当时的网络。
11. 服务空闲时点「安装 / 更新」，在「状态与流量」查看最近一次转发失败的时间、方向和原因。端口占用会自动重试，单条配置损坏只影响对应端口。整个配置文件无法读取时会暂停转发，恢复后自动重开。流量统计最多延后约 8 秒。

### 从源码运行时可选的中继管理模块

桌面端无需 `mobile_relay.py` 也能正常启动。如果不需要管理中继，在仓库根目录执行一次以下命令即可。若已启用稀疏检出，请跳过这一步，以免 `set` 覆盖现有规则。

```sh
git sparse-checkout set --no-cone '/*' '!/mobile_relay.py'
```

设置只影响当前工作区。Git 不再将该文件标记为已删除，正常 Pull 时也不会重新检出它。Git 仍会下载对应的文件对象，请确认这符合所在组织的安全政策。

需要管理中继、构建应用或运行完整测试套件时，先恢复完整工作区。

```sh
git sparse-checkout disable
```
