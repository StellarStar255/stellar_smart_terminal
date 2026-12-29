"""系统 ssh + ControlMaster 后端 —— 给 MFA/动态码堡垒机用的远程文件管理。

为什么不用 paramiko：JumpServer 这类堡垒机同时宣告 publickey/password/
keyboard-interactive，但真正能过的只有交互认证；paramiko 要么被密钥尝试打满
MaxAuthTries 掐线，要么在多步提示上和对端对不上。而系统 ssh 天然吃
~/.ssh/config —— Host 别名、IdentityFile、ProxyJump 跳板、IdentitiesOnly、
PreferredAuthentications 全部白拿，用户在终端里能连上的机器，这里就能连上。

做法（与「一次认证、长期复用」的目标严格对应）：
1. `mfa_login()` 开一条**主连接**：`ssh -M -N -f -o ControlPersist=8h`，动态码
   经 SSH_ASKPASS 喂进去，认证一次；
2. 之后所有操作（列目录/读写/上传下载）都是 `ssh -o ControlPath=<sock>`，
   复用那条已认证的连接，**不再有任何认证交互**，也没有每次握手的开销；
3. 文件操作走远端 POSIX 命令（ls/cat/mkdir/mv/rm/find/tar），不依赖 SFTP
   子系统 —— 有些堡垒机压根不开 sftp。

对外提供 ControlMasterSession，接口与 ssh_session.SSHSession 里被 Remote
Explorer 用到的那部分一致，面板可以直接换后端。

平台：ControlMaster 是 POSIX unix socket 的能力，Windows 的 OpenSSH 不支持
（is_supported() 会返回 False，调用方回落 paramiko）。
"""
import errno
import hashlib
import ipaddress
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import weakref
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace
from typing import Callable, Optional

from file_persistence import atomic_writer, file_sha256
from remote_edit import atomic_upload_command, RemoteFileConflictError
from ssh_process_io import ProcessPipeIO, TransferCancelledError, check_transfer_cancelled, transfer_cancelled
from PyQt6.QtCore import QObject, pyqtSignal

from app_logging import get_logger
from i18n import t
from ssh_session import (HostConfig, RemoteEntry, ssh_keepalive_args, verified_download_writer,
                         _add_tar_upload_entries, _worth_compressing, _write_upload_tar)

logger = get_logger(__name__)

# 单条远端命令的默认超时（秒）。传输类操作自己给更长的值。
CMD_TIMEOUT = 60
CONNECT_TIMEOUT = 12
LOGIN_TIMEOUT = 45          # 认证要等用户那边的堡垒机响应，给宽一点
DEFAULT_KEEP_HOURS = 8
_CHUNK = 256 * 1024         # 传输块大小（也是进度回调粒度）

# ControlPath 走 unix socket，sockaddr_un.sun_path 只有 104 字节，超了 ssh 直接
# 报 "too long for Unix domain socket"。macOS 的 TMPDIR 是
# /var/folders/xx/yyyy…/T/ 这种长路径，光目录就吃掉一半，再加上 ssh 建连时自己
# 追加的 .XXXXXXXXXXXXXXXX 随机后缀就爆了 —— 固定用 /tmp 下的短目录，并且自己
# 用短哈希当文件名（用 %r@%h:%p 的话主机名一长照样爆）。
_CTL_SUFFIX_BUDGET = 20     # ssh 建连时追加的随机后缀
_CTL_MAX = 100              # 留 4 字节余量


def _ctl_dir() -> str:
    for base in ("/tmp", tempfile.gettempdir()):
        d = os.path.join(base, "stellar-ssh")
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            return d
        except OSError:
            continue
    return ""


def control_path_for(cfg: HostConfig) -> str:
    """这台主机的控制套接字路径；建不出（太长/没临时目录）返回空串。"""
    d = _ctl_dir()
    if not d:
        return ""
    key = hashlib.sha1(
        f"{cfg.alias}|{cfg.hostname}|{cfg.port}|{cfg.user}".encode("utf-8")
    ).hexdigest()[:12]
    path = os.path.join(d, f"c-{key}")
    # /tmp 在 macOS 上是 /private/tmp 的软链，ssh 按解析后的真实路径算长度
    try:
        real = os.path.join(os.path.realpath(d), f"c-{key}")
    except OSError:
        real = path
    if len(real) + _CTL_SUFFIX_BUDGET > _CTL_MAX:
        return ""
    return path


def is_supported() -> bool:
    """当前平台/环境能不能用 ControlMaster 主连接。"""
    if sys.platform.startswith("win"):
        return False        # Windows 的 OpenSSH 不支持 ControlMaster
    return shutil.which("ssh") is not None


def ssh_target(cfg: HostConfig) -> str:
    """交给 ssh 的目标。

    优先用 ~/.ssh/config 里的 Host 别名——这样 HostName/User/Port/IdentityFile/
    ProxyJump 全部由 ssh 自己解析，和用户在终端里敲 `ssh <别名>` 完全一致。
    只有内存态主机（没进 config）才退回 user@host。
    """
    if cfg.raw:
        return cfg.alias
    return f"{cfg.user}@{cfg.hostname}" if cfg.user else cfg.hostname


def _q(s) -> str:
    """远端 shell 引用。所有用户输入进远端命令行的唯一入口，漏了就是命令注入。"""
    return shlex.quote("" if s is None else str(s))


def _qpath(p) -> str:
    """远端路径引用：`~` 被引号包住就不是家目录了，要换成 "$HOME"。"""
    s = "" if p is None else str(p)
    if s == "~":
        return '"$HOME"'
    if s.startswith("~/"):
        return '"$HOME"/' + shlex.quote(s[2:])
    return shlex.quote(s)


# `ls -lA --time-style=+%s` 的一行：
#   drwxr-xr-x  2 user group  4096 1712345678 名字里可以有空格
_LS_EPOCH_RE = re.compile(
    r"^([bcdlps-])(\S+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+(\d+)\s+(.+)$")
# 老的/非 GNU 的 ls 不认 --time-style，回退 `ls -lA`。时间列不能写成"随便三个
# 字段"——文件名里可以有空格，必须按已知日期格式卡死，否则名字会被吃掉一截。
_LS_DATE = (r"(?:\w{3}\s+\d{1,2}\s+(?:\d{1,2}:\d{2}|\d{4})"
            r"|\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
            r"(?:\s+[+-]\d{4})?)")
_LS_PLAIN_RE = re.compile(
    r"^([bcdlps-])(\S+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+("
    + _LS_DATE + r")\s+(.+)$")


def parse_ls_output(text: str, parent: str) -> list[RemoteEntry]:
    """把 `ls -lA` 的输出解析成 RemoteEntry 列表。

    这是本模块最容易出错的地方，所以单独导出以便测试：文件名里的空格、
    软链的 " -> target"、GNU/BSD 两种时间列都要吃得下。
    """
    out: list[RemoteEntry] = []
    for raw in (text or "").split("\n"):
        line = raw.rstrip("\r")
        if not line.strip() or re.match(r"^total\s", line, re.IGNORECASE):
            continue
        mtime = 0.0
        m = _LS_EPOCH_RE.match(line)
        if m:
            try:
                mtime = float(m.group(7))
            except ValueError:
                mtime = 0.0
        else:
            m = _LS_PLAIN_RE.match(line)
            if not m:
                continue
            # ISO 日期能直接解出时间戳；`Jul 10 12:33` 缺年份，不猜
            date_txt = m.group(7)
            if re.match(r"^\d{4}-\d{2}-\d{2}", date_txt):
                try:
                    mtime = time.mktime(time.strptime(
                        date_txt[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S"))
                except ValueError:
                    try:
                        mtime = time.mktime(time.strptime(
                            date_txt[:16], "%Y-%m-%d %H:%M"))
                    except ValueError:
                        mtime = 0.0
        type_char = m.group(1)
        try:
            size = int(m.group(6))
        except ValueError:
            size = 0
        name = m.group(8)
        if type_char == "l":
            i = name.find(" -> ")
            if i > 0:
                name = name[:i]
        if name in (".", ".."):
            continue
        # 软链当普通文件对待（面板里双击会走 stat，届时按目标类型解析），
        # 但 is_link 如实上报——与 paramiko 后端 listdir_attr 的口径一致
        out.append(RemoteEntry(
            name=name,
            path=posixpath.join(parent, name) if parent else name,
            is_dir=(type_char == "d"),
            is_link=(type_char == "l"),
            size=size,
            mtime=mtime,
        ))
    return out


class MasterNotRunning(RuntimeError):
    """主连接不在了 —— 需要用户重新做一次 MFA 登录。"""


def _login_env(askpass: str) -> dict:
    """登录那条 ssh 的环境。动态码/密码**不在**这里：`-f` 转后台的常驻主连接会
    完整继承环境变量，同用户 `ps -E` / /proc/<pid>/environ 能读，且随
    ControlPersist 活好几个小时。答案走 askpass 同目录下的 0600 文件
    （见 _write_secret_files），登录一返回整个目录就删。"""
    env = dict(os.environ)
    env.update({
        # 老版本 ssh 没有 DISPLAY 就不调 askpass
        "DISPLAY": env.get("DISPLAY") or "stellar:0",
        "SSH_ASKPASS": askpass,
        # 有/无 tty 都强制走 askpass（OpenSSH >= 8.4）
        "SSH_ASKPASS_REQUIRE": "force",
    })
    # 万一外层环境里残留了旧版的变量名，也别带进去
    env.pop("STELLAR_SSH_CODE", None)
    env.pop("STELLAR_SSH_PASSWORD", None)
    return env


_SECRET_CODE_FILE = "code"
_SECRET_PASSWORD_FILE = "password"


def _write_secret_files(tmpdir: str, code: str, password: str) -> None:
    """把动态码/密码写成 askpass 同目录下的 0600 文件（目录本身 0700）。"""
    for name, value in ((_SECRET_CODE_FILE, code or ""),
                        (_SECRET_PASSWORD_FILE, password or "")):
        path = os.path.join(tmpdir, name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value)      # 不带换行：askpass 用 cat 原样吐出


_ASKPASS_SCRIPT = """#!/bin/sh
# ssh 没有 tty 时用这个程序取答案；$1 是服务器的提示语。
# 认出「密码」类提示就回密码，其余（[MFA auth] / Verification code / 验证码…）
# 一律回动态码。两个值放在本脚本同目录的 0600 文件里（不走环境变量：转后台的
# 主连接会把环境带走一整个 ControlPersist 周期），登录一结束整目录即删。
d=$(dirname "$0")
case "$1" in
  *[Pp]assword*|*[Pp]assphrase*|*密码*|*口令*) cat "$d/password" ;;
  *) if [ -s "$d/code" ]; then cat "$d/code"; else cat "$d/password"; fi ;;
esac
"""


def mfa_login(cfg: HostConfig, code: str = "", password: str = "",
              hours: int = DEFAULT_KEEP_HOURS) -> str:
    """输一次动态码，开一条常驻主连接。返回 ControlPath。

    平时的调用都带 BatchMode=yes（绝不弹交互提示，否则后台线程会被挂死），
    于是要动态码的堡垒机一律 "Permission denied (keyboard-interactive)"。
    这里单独开一条 `-M -N -f` 的主连接把码喂进去认证一次，之后所有普通调用
    靠同一个 ControlPath 复用它，不再需要任何交互。
    """
    if not is_supported():
        raise RuntimeError("这个平台不支持 ssh 主连接（ControlMaster）")
    ctl = control_path_for(cfg)
    if not ctl:
        raise RuntimeError("ControlPath 建不出来（临时目录路径太长）")
    if not code and not password:
        raise ValueError("没填动态码")
    tmpdir = tempfile.mkdtemp(prefix="stellar-askpass-")   # mkdtemp 本身 0700
    askpass = os.path.join(tmpdir, "askpass.sh")
    try:
        with open(askpass, "w", encoding="utf-8") as fh:
            fh.write(_ASKPASS_SCRIPT)
        os.chmod(askpass, 0o700)
        _write_secret_files(tmpdir, code, password)
        persist = _persist_value(hours)
        qos = interactive_ipqos(cfg)
        # 上次主连接死了会留下 socket 文件：不清掉，ssh 会「disabling
        # multiplexing」退化成普通连接、返回 0——假成功 + 一条永生的后台 ssh
        _clear_stale_socket(cfg, ctl)
        args = _master_args(cfg, ctl, persist, batch=False, qos=qos)
        proc = subprocess.run(
            args, env=_login_env(askpass),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=LOGIN_TIMEOUT,
        )
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        if proc.returncode == 0:
            _reject_degraded_master(cfg, ctl, err)
            logger.info("[SSH-CTL] %s: master connection up (persist=%s)",
                        cfg.alias, persist)
            _mark_master_qos(cfg, ctl, qos)
            return ctl
        tail = " · ".join([l for l in err.split("\n") if l.strip()][-3:])
        raise RuntimeError(tail or f"ssh 退出码 {proc.returncode}")
    except subprocess.TimeoutExpired:
        raise RuntimeError("登录超时（堡垒机没有在预期时间内完成认证）")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _persist_value(hours) -> str:
    """hours=0 是「不自动断开」→ ControlPersist=yes（一直留着，直到被显式关掉
    或机器重启）；其余按小时数，上限 24h。"""
    return "yes" if int(hours or 0) <= 0 else f"{min(24, int(hours))}h"


_IPQOS_CACHE: dict = {}      # ssh 目标 → 交互会话的 DSCP 类别


def interactive_ipqos(cfg: HostConfig) -> str:
    """这台主机上 ssh 给「交互会话」用的 DSCP 类别（`ssh -G` 的 ipqos 第一个值）。

    OpenSSH 的 IPQoS 默认是「交互 / 非交互」两档（新版 ef / cs0，旧版
    af21 / cs1），而且在连接建立时设一次就锁定。`-M -N` 的常驻主连接被判
    成非交互 → 整条连接（含挂在上面的所有端口转发）都打最低档标记；用户
    手敲的 `ssh -L` 带 shell 是交互会话 → 打 EF / AF21。在有拥塞的
    Wi-Fi / VPN 上，EF 走优先队列、CS1 甚至被当"scavenger"限速，表现就是
    应用里的转发比手敲命令慢一大截。建主连接时显式按交互档标记，让转发
    流量与用户手敲的 ssh 完全同级。按 `ssh -G <目标>` 取值而不是写死，
    这样与用户本机 OpenSSH 版本及 ~/.ssh/config 里的 IPQoS 设置一致。
    """
    return _probe_ipqos(cfg)[0]


def _probe_ipqos(cfg: HostConfig) -> tuple:
    """(交互档, 是否为探测失败的回退值)。interactive_ipqos 只要前者；
    master_is_pre_qos 还要知道后者——回退值不能拿去和记账比。"""
    target = ssh_target(cfg)
    cached = _IPQOS_CACHE.get(target)
    if cached:
        return cached, False
    val = ""
    try:
        proc = subprocess.run(
            ["ssh", "-G", target], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
        for line in (proc.stdout or b"").decode("utf-8", "replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "ipqos":
                val = parts[1]
                break
    except (subprocess.SubprocessError, OSError) as e:
        logger.debug("interactive_ipqos: ssh -G failed: %s", e)
    if not val:
        # ssh -G 没跑成 / 没报 ipqos：回退到 ef（现代 OpenSSH ≥7.8 交互会话
        # 的默认档），**不是**旧的 af21——一次瞬时失败不能把主连接标成低优先级
        # DSCP，那正是要避免的「转发比手敲 ssh 慢」。且**不缓存**回退值：下次
        # 重试，免得一次抖动把整个进程里之后建的所有主连接都钉成回退档。
        return "ef", True
    _IPQOS_CACHE[target] = val
    return val, False


def _qos_marker_path(ctl: str) -> str:
    """记录主连接用了什么 IPQoS 的旁路文件（与 control socket 同目录同名 + .qos）。"""
    return ctl + ".qos"


def _mark_master_qos(cfg: HostConfig, ctl: str, qos: str = "") -> None:
    """主连接建成后记下它**实际打的** IPQoS 档；socket 读不出 TOS，只能旁路记账。

    传入建连时算好的 qos，保证记账值 == 主连接真正用的标记。别在这里再算一次
    interactive_ipqos：两次 ssh -G 之间取值可能不同（缓存未命中/回退），记账
    与实际打的档一旦对不上，下面的 master_is_pre_qos 会误判成「过期」反复重建。"""
    try:
        with open(_qos_marker_path(ctl), "w", encoding="utf-8") as fh:
            fh.write(qos or interactive_ipqos(cfg))
    except OSError as e:
        logger.debug("_mark_master_qos failed: %s", e)


def _read_master_qos(ctl: str) -> str:
    """读旁路记账里主连接建连时用的 IPQoS 档；没有 / 读不出返回空串。"""
    try:
        with open(_qos_marker_path(ctl), "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def master_is_pre_qos(cfg: HostConfig) -> bool:
    """主连接在，但它的 IPQoS 档跟「现在该用的交互档」对不上 —— 需要重建。

    两种情形都会让挂在上面的端口转发跑在低优先级 DSCP 上、比手敲 ssh 慢：
    (a) 没有 .qos 记账文件 = 「按交互档打 IPQoS」这个修复之前建的老连接；
    (b) 记的档 != 当前 ssh -G 的交互档 = 当年 ssh -G 瞬时失败被记成回退档
        （老版本回退是 af21），或用户改了 ~/.ssh/config 里的 IPQoS。
    ControlPersist=yes 的主连接跨应用重启常驻，所以升级 / 改配置后要能认出并
    重建——非 MFA 主机静默重建，MFA 主机提示用户重登（见面板）。
    """
    ctl = control_path_for(cfg)
    if not (ctl and os.path.exists(ctl)):
        return False
    marked = _read_master_qos(ctl)
    if not marked:
        return True                          # 修复前的老连接，没记账
    current, fallback = _probe_ipqos(cfg)
    if fallback:
        # ssh -G 这次没跑成，拿不到「现在该用的档」——不知道就当没过期。
        # 回退值不缓存（见 _probe_ipqos），要是拿它来比，记账是 af21 的老版本
        # 主连接每次连接都会被判成不一致、反复重建，把搭在上面的终端全掐断。
        return False
    return marked != current                 # 记的档与当前交互档不一致


def refresh_master(cfg: HostConfig, password: str = "",
                   hours: int = DEFAULT_KEEP_HOURS) -> str:
    """关掉现有主连接再按当前参数重建（用于把修复前的老主连接换成新标记）。"""
    master_exit(cfg)
    ctl = control_path_for(cfg)
    if ctl:
        for _ in range(20):          # -O exit 是异步收尾，等 socket 消失
            if not os.path.exists(ctl):
                break
            time.sleep(0.1)
        # 等完还在 = 主连接早死了、exit 没人应，留下的是陈旧 socket
        _clear_stale_socket(cfg, ctl)
    return ensure_master(cfg, password=password, hours=hours)


def _master_args(cfg: HostConfig, ctl: str, persist: str, batch: bool,
                 qos: str = "") -> list:
    """建常驻主连接的 ssh 命令行（-M -N -f）。batch=True 时绝不弹交互提示：
    只靠密钥 / agent / ~/.ssh/config 认证，不行就立刻失败。"""
    args = [
        "ssh",
        "-o", f"BatchMode={'yes' if batch else 'no'}",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"ConnectTimeout={CONNECT_TIMEOUT + 13}",
        *ssh_keepalive_args(cfg),
        "-o", "NumberOfPasswordPrompts=1",
        "-o", "ControlMaster=yes",
        "-o", f"ControlPath={ctl}",
        "-o", f"ControlPersist={persist}",
        # 端口转发都挂在这条连接上：按交互会话档打 DSCP（见 interactive_ipqos）
        "-o", f"IPQoS={qos or interactive_ipqos(cfg)}",
    ]
    if not cfg.raw:
        # 内存态主机（没进 ~/.ssh/config）才需要我们自己补端口/密钥
        if cfg.port and cfg.port != 22:
            args += ["-o", f"Port={int(cfg.port)}"]
        if cfg.identity_file and os.path.isfile(cfg.identity_file):
            args += ["-o", f"IdentityFile={cfg.identity_file}"]
            if batch:
                # 零交互的密钥尝试只用指定的这把：agent 里的公钥会被逐个试，
                # 正是把堡垒机 MaxAuthTries 打满/被限速的场景（同 _base_args）
                args += ["-o", "IdentitiesOnly=yes"]
    args += ["-N", "-f", ssh_target(cfg)]
    return args


class NeedsPassword(RuntimeError):
    """密钥 / agent 认证不过，得要个密码再试。"""


def start_master_with_keys(cfg: HostConfig, hours: int = DEFAULT_KEEP_HOURS) -> str:
    """只靠密钥 / agent / ssh_config 建主连接（BatchMode=yes，零交互）。返回 ControlPath。"""
    if not is_supported():
        raise RuntimeError("这个平台不支持 ssh 主连接（ControlMaster）")
    ctl = control_path_for(cfg)
    if not ctl:
        raise RuntimeError("ControlPath 建不出来（临时目录路径太长）")
    qos = interactive_ipqos(cfg)
    _clear_stale_socket(cfg, ctl)      # 见 mfa_login 里的说明
    args = _master_args(cfg, ctl, _persist_value(hours), batch=True, qos=qos)
    try:
        proc = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=LOGIN_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError("连接超时")
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    if proc.returncode == 0:
        _reject_degraded_master(cfg, ctl, err)
        logger.info("[SSH-CTL] %s: master connection up via keys", cfg.alias)
        _mark_master_qos(cfg, ctl, qos)
        return ctl
    tail = " · ".join([l for l in err.split("\n") if l.strip()][-2:])
    raise RuntimeError(tail or f"ssh 退出码 {proc.returncode}")


def ensure_master(cfg: HostConfig, password: str = "",
                  hours: int = DEFAULT_KEEP_HOURS) -> str:
    """确保这台主机有一条活着的主连接（端口转发要挂在它上面）。

    不需要动态码的普通主机也能用：给了密码（面板缓存的 / 用户刚输的）就直接
    用密码建——那说明这台机器密钥本来就不过，再拿密钥去撞一次只会白吃一次
    MaxAuthTries；没密码先试密钥 / agent（零交互），不行抛 NeedsPassword，
    让 UI 去要密码。返回 ControlPath。
    """
    if master_alive(cfg):
        return control_path_for(cfg)
    _clear_stale_socket(cfg, checked_dead=True)
    if password:
        return mfa_login(cfg, code="", password=password, hours=hours)
    try:
        return start_master_with_keys(cfg, hours)
    except RuntimeError as e:
        raise NeedsPassword(str(e))


def master_socket_exists(cfg: HostConfig) -> bool:
    """控制套接字文件在不在。

    纯文件系统检查、不起进程，所以可以在 UI 线程里随便调（master_alive 要
    起一条 ssh，最坏会阻塞几秒，只能在工作线程里调）。套接字在不代表主连接
    一定活着——真要确认还得 master_alive。
    """
    ctl = control_path_for(cfg)
    return bool(ctl) and os.path.exists(ctl)


def master_alive(cfg: HostConfig) -> bool:
    """主连接还在不在（ssh -O check）。"""
    if not is_supported():
        return False
    ctl = control_path_for(cfg)
    if not ctl or not os.path.exists(ctl):
        return False
    try:
        proc = subprocess.run(
            ["ssh", "-O", "check", "-o", f"ControlPath={ctl}", ssh_target(cfg)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=8,
        )
        return proc.returncode == 0
    except Exception:
        logger.debug("master_alive check failed", exc_info=True)
        return False


# Multiplexed clients get identical exit notices for timeout and -O exit.
# Share one marker across current panes, without keeping closed panes alive.
_exit_markers = weakref.WeakValueDictionary()
_exit_lock = threading.Lock()


def master_exit_marker(ctl: str) -> threading.Event:
    with _exit_lock:
        return _exit_markers.setdefault(ctl, threading.Event())


def master_exit(cfg: HostConfig) -> bool:
    """关掉主连接（ssh -O exit）。下次操作需要重新 MFA 登录。"""
    if not is_supported():
        return False
    ctl = control_path_for(cfg)
    if not ctl:
        return False
    # Mark before launching ssh: the clients can exit before -O returns.
    marker = master_exit_marker(ctl)
    marker.set()
    try:
        proc = subprocess.run(
            ["ssh", "-O", "exit", "-o", f"ControlPath={ctl}", ssh_target(cfg)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=8,
        )
        success = proc.returncode == 0
    except Exception:
        logger.debug("master_exit failed", exc_info=True)
        success = False
    with _exit_lock:
        if _exit_markers.get(ctl) is marker:
            if success:
                del _exit_markers[ctl]
            else:
                marker.clear()
    return success


_MASTER_PID_RE = re.compile(r"pid=(\d+)")


def master_pid(cfg: HostConfig) -> int:
    """活着的主连接的 pid（`ssh -O check` 成功时 stderr 是
    `Master running (pid=NNN)`）；主连接不在 / 拿不到返回 0。"""
    if not is_supported():
        return 0
    ctl = control_path_for(cfg)
    if not ctl or not os.path.exists(ctl):
        return 0
    try:
        proc = subprocess.run(
            ["ssh", "-O", "check", "-o", f"ControlPath={ctl}", ssh_target(cfg)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=8,
        )
    except Exception:
        logger.debug("master_pid check failed", exc_info=True)
        return 0
    if proc.returncode != 0:
        return 0
    text = (proc.stderr or b"").decode("utf-8", "replace") + \
        (proc.stdout or b"").decode("utf-8", "replace")
    m = _MASTER_PID_RE.search(text)
    return int(m.group(1)) if m else 0


def _processes_with_control_path(ctl: str) -> list:
    """命令行里带 `ControlPath=<ctl>` 的进程 → [(pid, 命令行)]。

    用 `ps -axo pid=,command=` 而不是 pgrep：macOS 的 pgrep 没有 -a、Linux
    的 -l 只给进程名，两边都拿不到完整命令行；这里要靠命令行分辨主连接 /
    搭车的终端 / 一次性的 -O 控制命令。拿不到返回空表。
    """
    if not ctl:
        return []
    needle = f"ControlPath={ctl}"
    try:
        proc = subprocess.run(["ps", "-axo", "pid=,command="],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        logger.debug("_processes_with_control_path: ps failed", exc_info=True)
        return []
    rows = []
    for line in (proc.stdout or b"").decode("utf-8", "replace").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        cmd = parts[1]
        # 精确到整个参数：ControlPath=/tmp/x/c-ab 不能匹配到 c-abc
        if needle + " " in cmd + " ":
            rows.append((int(parts[0]), cmd))
    return rows


def master_riders(cfg: HostConfig) -> list:
    """搭在这台主机主连接上的**终端 ssh**的 pid 列表（跨窗口）。

    终端标签的 ssh 由 build_ssh_terminal_command 生成：`ControlMaster=no`
    + 同一个 ControlPath，没有 BatchMode（那是面板后台命令 / 转发操作的
    一次性进程）、也不是 `-O` 控制命令。重建主连接会把它们全部掐断，所以
    重建前要先看一眼有没有人搭车。
    """
    if not is_supported():
        return []
    ctl = control_path_for(cfg)
    pids = []
    for pid, cmd in _processes_with_control_path(ctl):
        if pid == os.getpid():
            continue
        if "ControlMaster=yes" in cmd or "BatchMode=yes" in cmd:
            continue
        if " -O " in f" {cmd} ":
            continue
        pids.append(pid)
    return pids


def _clear_stale_socket(cfg: HostConfig, ctl: str = "", *,
                        checked_dead: bool = False) -> bool:
    """socket 文件在、主连接却不应答 → 陈旧 socket，unlink（连同 .qos 记账）。

    OpenSSH 遇到 ControlPath 已存在会 `disabling multiplexing` 后照常连、返回 0：
    建连看起来成功，实际上是一条 `-N -f` 的普通后台连接，永远没人收它。
    checked_dead=True 表示调用方刚做过 master_alive() 且为假，省一次 -O check。
    返回是否真的清掉了什么。
    """
    ctl = ctl or control_path_for(cfg)
    if not ctl or not os.path.exists(ctl):
        return False
    if not checked_dead and master_alive(cfg):
        return False
    cleared = False
    for path in (ctl, _qos_marker_path(ctl)):
        try:
            os.unlink(path)
            cleared = True
        except FileNotFoundError:
            pass   # .qos 记账文件本来就可能不存在（老版本建的主连接没记账）
        except OSError as e:
            logger.warning("[SSH-CTL] %s: cannot remove stale %s: %s",
                           cfg.alias, path, e)
    if cleared:
        logger.info("[SSH-CTL] %s: removed stale control socket %s", cfg.alias, ctl)
    return cleared


_MUX_DISABLED_RE = re.compile(r"disabling multiplexing|already exists", re.IGNORECASE)


def _reject_degraded_master(cfg: HostConfig, ctl: str, stderr: str) -> None:
    """建主连接的 ssh 返回 0 但 stderr 说 multiplexing 被关掉 → 这不是主连接。

    `-N -f` 已经把它转到后台、父进程退出，拿不到 pid；按命令行找
    （ControlMaster=yes + 同一个 ControlPath），排除 -O check 报的真主连接
    （并发建连撞上时那条是好的），其余杀掉，再抛错让调用方重试。
    """
    if not _MUX_DISABLED_RE.search(stderr or ""):
        return
    keep = master_pid(cfg)
    for pid, cmd in _processes_with_control_path(ctl):
        if pid in (keep, os.getpid()) or "ControlMaster=yes" not in cmd:
            continue
        try:
            _kill_wait(pid)
            logger.info("[SSH-CTL] %s: killed degraded background ssh pid %s",
                        cfg.alias, pid)
        except RuntimeError as e:
            logger.warning("[SSH-CTL] %s: %s", cfg.alias, e)
    raise RuntimeError(
        "控制套接字被占用，ssh 退化成了普通连接（disabling multiplexing），"
        "没有建成主连接；已清理，请重试")


# ---------- 端口转发（挂在已有主连接上） ----------
# `ssh -O forward/cancel` 是对**已经建好的主连接**下指令，不重新认证 ——
# 这是要动态码的堡垒机唯一可行的路子（想临时开个端口转发，总不能再输一次码）。

_FWD_HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")
FORWARD_TYPES = ("L", "R", "D")
_FORWARD_STATE_LOCK = threading.RLock()


def _forward_socket_identity(ctl):
    """A replacement master must never inherit its predecessor's forward state."""
    try:
        info = os.stat(ctl)
        if stat.S_ISSOCK(info.st_mode):
            return [info.st_dev, info.st_ino, info.st_ctime_ns]
    except OSError:
        # Missing/inaccessible sockets have no identity we can safely trust.
        pass
    return None


def _forward_identity(spec):
    return json.dumps(forward_args(spec), separators=(',', ':'))


def _read_forward_state(ctl, identity):
    try:
        with open(ctl + '.forwards.json', encoding='utf-8') as stream:
            state = json.load(stream)
        if (isinstance(state, dict) and state.get('socket') == identity
                and isinstance(state.get('rules'), dict)):
            return state['rules']
    except (OSError, ValueError):
        # Missing or corrupt optional metadata means status is unverified.
        pass
    return {}


def _record_forward_state(ctl, identity, spec, active):
    # Metadata failure must not turn a successful SSH operation into a UI failure.
    if identity is None:
        return
    try:
        import fcntl
        with _FORWARD_STATE_LOCK, open(ctl + '.forwards.lock', 'a') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if _forward_socket_identity(ctl) != identity:
                return
            rules = _read_forward_state(ctl, identity)
            rules[_forward_identity(spec)] = active
            with atomic_writer(ctl + '.forwards.json') as stream:
                json.dump({'socket': identity, 'rules': rules}, stream)
    except (OSError, ValueError, ImportError):
        logger.warning('Could not save forwarding status', exc_info=True)


def forward_statuses(cfg: HostConfig, specs: list) -> list:
    """Read-only reconciliation. Never open/cancel a forward to discover its state.

    Remote listeners cannot be enumerated through portable OpenSSH mux commands;
    only successful operations recorded for this exact master are trusted.
    """
    result = ['invalid' if forward_rule_error(spec) else None for spec in specs]
    if all(state == 'invalid' for state in result):
        return result
    ctl = control_path_for(cfg)
    identity = _forward_socket_identity(ctl) if ctl else None
    pid = master_pid(cfg)
    if not pid:
        return [state or ('unknown' if identity else 'stopped') for state in result]
    records = _read_forward_state(ctl, identity) if identity else {}
    for i, spec in enumerate(specs):
        if result[i] == 'invalid':
            continue
        recorded = records.get(_forward_identity(spec))
        if str(spec.get('type') or 'L').upper() == 'R':
            result[i] = ('running' if recorded is True else
                         'stopped' if recorded is False else 'unknown')
            continue
        try:
            busy = local_port_busy(spec.get('bind_host') or '127.0.0.1',
                                   spec.get('bind_port'))
        except OSError:
            result[i] = 'unknown'
            continue
        if not busy:
            result[i] = 'stopped'
        else:
            holders = port_holders(spec.get('bind_port'))
            own_only = bool(holders) and all(owner == pid for _, owner in holders)
            result[i] = 'running' if recorded is True and own_only else 'unknown'
    # The connection may have been replaced while lsof was running.
    if identity != (_forward_socket_identity(ctl) if ctl else None):
        return ['invalid' if state == 'invalid' else 'unknown' for state in result]
    return result


def _fwd_port(value) -> str:
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"端口不合法: {value}")
    if not 1 <= n <= 65535:
        raise ValueError(f"端口要在 1-65535 之间: {value}")
    return str(n)


def _fwd_host(value, default: str) -> str:
    v = str(value or default or "").strip()
    if not _FWD_HOST_RE.match(v):
        raise ValueError(f"主机名/地址不合法: {v}")
    return v


def forward_args(spec: dict) -> list:
    """把一条转发规则转成 ssh 参数（-L/-R/-D）。规则不合法直接抛 ValueError。"""
    if not isinstance(spec, dict):
        raise ValueError(t('remote.fwd_rule_invalid'))
    kind = str(spec.get("type") or "L").upper()
    if kind not in FORWARD_TYPES:
        raise ValueError(f"未知的转发类型: {kind}")
    bind = f'{_fwd_host(spec.get("bind_host"), "127.0.0.1")}:{_fwd_port(spec.get("bind_port"))}'
    if kind == "D":
        return ["-D", bind]
    host = str(spec.get('dest_host') or '127.0.0.1').strip()
    if ':' in host:
        host = host.removeprefix('[').removesuffix(']')
        if not re.fullmatch(r'[A-Za-z0-9_.:%-]+', host):
            raise ValueError(f"主机名/地址不合法: {host}")
        host = f'[{ipaddress.IPv6Address(host)}]'
    else:
        host = _fwd_host(host, '127.0.0.1')
    dest = f'{host}:{_fwd_port(spec.get("dest_port"))}'
    return [("-R" if kind == "R" else "-L"), f"{bind}:{dest}"]


def forward_rule_error(spec) -> str:
    """Validate one saved rule without preventing its neighbours from running."""
    try:
        forward_args(spec)
    except ValueError as exc:
        return str(exc)
    return ''


def forward_label(spec: dict) -> str:
    """一条转发的人话描述（UI 与日志共用）。"""
    bind = f'{spec.get("bind_host") or "127.0.0.1"}:{spec.get("bind_port")}'
    kind = str(spec.get("type") or "L").upper()
    if kind == "D":
        return f"SOCKS5 {bind}"
    dest = f'{spec.get("dest_host") or "127.0.0.1"}:{spec.get("dest_port")}'
    return (f"远端 {bind} → 本机 {dest}" if kind == "R"
            else f"本机 {bind} → 远端 {dest}")


def local_port_busy(host: str, port) -> bool:
    """本机端口是否已被占用（-L/-D 是在本机开监听）。

    ssh 端口占用时只会甩一句 "Port forwarding failed"，看不出是谁占的；
    自己先 bind 一下，能提前给出准确得多的报错。
    """
    import socket
    p = int(_fwd_port(port))
    host = host or '127.0.0.1'
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # 和 OpenSSH 的转发监听一致：允许复用已关闭连接留下的 TIME_WAIT。
        # 普通 bind 会把刚停止的转发误判为占用，即使 lsof 没有任何监听进程。
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, p))
        # 某些系统允许 REUSEADDR socket 绑定同一地址，但不允许同时监听。
        # 必须检查 listen，避免把仍在工作的监听器当成空闲端口。
        s.listen(1)
        return False
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            return True
        raise LocalBindError(host, p, exc) from exc
    finally:
        if s is not None:
            s.close()


class LocalBindError(OSError):
    """A failed bind is not necessarily a port conflict."""

    def __init__(self, host, port, original):
        import socket
        self.kind = ('dns' if isinstance(original, socket.gaierror) else
                     'permission' if original.errno in (errno.EACCES, errno.EPERM) else
                     'address' if original.errno == errno.EADDRNOTAVAIL else 'other')
        super().__init__(original.errno, t('remote.fwd_bind_' + self.kind,
                                         host=host, port=port, error=str(original)))


def port_holders(port) -> list:
    """查谁占着这个端口（lsof）→ [(进程名, pid), ...]；查不出来返回空表。"""
    try:
        proc = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        return []
    names = []
    for line in (proc.stdout or b"").decode("utf-8", "replace").split("\n")[1:]:
        cols = line.split()
        if len(cols) > 1 and cols[0] and cols[1].isdigit():
            pair = (cols[0], int(cols[1]))
            if pair not in names:
                names.append(pair)
    return names


def who_holds_port(port) -> str:
    """查谁占着这个端口；查不出来返回空串。"""
    return "、".join(f"{n}(pid {p})" for n, p in port_holders(port))


class LocalPortBusy(RuntimeError):
    """-L/-D 要监听的本机端口已被占用。holders: [(进程名, pid)]。"""

    def __init__(self, port, holders: list, recoverable: bool = False):
        self.port = port
        self.recoverable = recoverable
        self.holders = list(holders)
        who = "、".join(f"{n}(pid {p})" for n, p in self.holders)
        super().__init__(f"本机端口 {port} 已被占用" + (f"：{who}" if who else ""))

    def held_by_ssh_only(self) -> bool:
        """占端口的全是 ssh 进程（大概率是残留的转发/主连接，可以强制释放）。"""
        return bool(self.holders) and all(n == "ssh" for n, _ in self.holders)


def _kill_wait(pid: int, timeout: float = 2.0) -> None:
    """TERM → 等 → KILL。进程已不在视为成功。"""
    import signal
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            raise RuntimeError(f"没有权限结束进程 {pid}")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)


def _forward_owned(cfg: HostConfig, spec: dict, holders: list) -> bool:
    ctl = control_path_for(cfg)
    identity = _forward_socket_identity(ctl) if ctl else None
    if identity is None or _read_forward_state(ctl, identity).get(_forward_identity(spec)) is not True:
        return False
    own = master_pid(cfg)
    return bool(own and holders) and all(pid == own for _, pid in holders)


def forward_force_apply(cfg: HostConfig, spec: dict, mfa: bool = False,
                        password: str = "") -> str:
    """Recover only this application's recorded rule on its current master.

    Never kill an SSH process or rebuild a master: either action can disconnect
    unrelated terminal sessions and forwards. Credentials are retained in the
    public signature for existing callers but no reauthentication is performed.
    """
    kind = str(spec.get("type") or "L").upper()
    host = spec.get("bind_host") or "127.0.0.1"
    port = spec.get("bind_port")
    forward_args(spec)
    if kind != "R" and local_port_busy(host, port):
        holders = port_holders(port)
        if not _forward_owned(cfg, spec, holders):
            raise LocalPortBusy(port, holders)
        forward_apply(cfg, spec, cancel=True)
        # If cancellation did not release the listener, report the conflict.
        # Do not escalate from cancelling one rule to terminating a connection.
    return forward_apply(cfg, spec, cancel=False)


def forward_apply(cfg: HostConfig, spec: dict, cancel: bool = False) -> str:
    """在已有主连接上加/撤一条端口转发。返回 ssh 的输出（通常为空）。

    没有主连接就直接报错——建主连接要动态码，那是 UI 该引导用户去做的事。
    """
    if not is_supported():
        raise RuntimeError("这个平台不支持 ssh 主连接（ControlMaster）")
    ctl = control_path_for(cfg)
    if not ctl:
        raise RuntimeError("ControlPath 建不出来（临时目录路径太长）")
    args = forward_args(spec)
    identity = _forward_socket_identity(ctl)
    if not cancel and str(spec.get("type") or "L").upper() != "R":
        # -L/-D 在本机开监听：先自查端口占用，给出比 ssh 有用得多的报错
        host = spec.get("bind_host") or "127.0.0.1"
        port = spec.get("bind_port")
        if local_port_busy(host, port):
            holders = port_holders(port)
            raise LocalPortBusy(port, holders, _forward_owned(cfg, spec, holders))
    try:
        proc = subprocess.run(
            ["ssh", "-O", ("cancel" if cancel else "forward"),
             "-o", f"ControlPath={ctl}", "-o", "LogLevel=ERROR",
             *args, ssh_target(cfg)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=15)
    except subprocess.TimeoutExpired as exc:
        _record_forward_state(ctl, identity, spec, None)
        raise RuntimeError(t('remote.fwd_timeout')) from exc
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    err = (proc.stderr or b"").decode("utf-8", "replace").strip()
    # OpenSSH explicitly confirms that this exact rule is absent. Cancellation
    # is idempotent in this case, including the generic failure summary that
    # newer clients append. Never hide other errors (e.g. a dead control socket).
    missing_messages = {
        'mux_client_forward: forwarding request failed: port not forwarded',
        'forwarding request failed: port not forwarded',
    }
    error_lines = {line.strip().lower() for line in err.splitlines() if line.strip()}
    if (cancel and error_lines & missing_messages
            and error_lines <= missing_messages | {'master cancel forward request failed',
                                                    'muxclient: master cancel forward request failed'}):
        _record_forward_state(ctl, identity, spec, False)
        return out
    # OpenSSH 的 SSHMUX_COMMAND_CANCEL_FWD 在撤销失败时 error() 后仍
    # exit(0)，不能只信退出码，否则 UI 会把还活着的转发标成已停用。
    # 上面固定 ERROR 级别，避免 ssh_config 的 LogLevel=QUIET 吞掉错误。
    cancel_failed = cancel and any(message in err.lower() for message in (
        "forwarding request failed", "master refused forwarding request",
        "master cancel forward request failed",
    ))
    if proc.returncode != 0 or cancel_failed:
        err = err or out
        tail = " · ".join([l for l in err.split("\n") if l.strip()][-2:])
        if "control socket connect" in err.lower() or "no such file" in err.lower():
            raise MasterNotRunning(t('remote.fwd_master_gone'))
        raise RuntimeError(tail or f"ssh -O {'cancel' if cancel else 'forward'} "
                                   f"退出码 {proc.returncode}")
    _record_forward_state(ctl, identity, spec, not cancel)
    return out


class _ChannelUnavailable(RuntimeError):
    pass


class ControlMasterSession(QObject):
    """复用系统 ssh 主连接的远程会话。

    接口与 ssh_session.SSHSession 中被 Remote Explorer 用到的那部分一致
    （submit/listdir/stat/mkdir/rename/remove/upload/download/…），面板可以
    直接换后端。所有远端操作都是一条 `ssh -o ControlPath=<sock> … <命令>`，
    复用已认证的主连接，不再有任何认证交互。
    """

    supports_archive_item_selection = True
    connected = pyqtSignal()
    connect_failed = pyqtSignal(str)
    disconnected = pyqtSignal()
    host_key_check_degraded = pyqtSignal(str)

    def __init__(self, host_config: HostConfig, parent: Optional[QObject] = None):
        super().__init__(parent)
        self.host_config = host_config
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"sshctl-{host_config.alias}")
        self._listing_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sshctl-listing")
        self._lock = threading.Lock()
        self._listing_lock = threading.Lock()
        self._serial_listing = threading.Event()
        self._home: Optional[str] = None
        self._alive = False
        self._listdir_cache: dict[str, tuple[float, list[RemoteEntry]]] = {}
        self._cache_ttl = 30.0
        self._cache_lock = threading.Lock()
        self._cache_revision = 0
        self._remote_has_tar: Optional[bool] = None
        self._remote_has_gzip: Optional[bool] = None
        # 在跑的子进程：abort() 要能立刻把它们杀掉（取消卡住的传输）
        self._procs: set = set()
        self._procs_lock = threading.Lock()
        self._aborted = False
        self._abort_generation = 0
        self._closed = False
        self._operation = threading.local()

    # ---------- 生命周期 ----------

    def used_otp_auth(self) -> bool:
        """这条后端天生就是给动态码主机用的。"""
        return True

    def is_connected(self) -> bool:
        return self._alive

    def is_alive(self) -> bool:
        return self._alive and master_socket_exists(self.host_config)

    def connect_async(self, password_provider=None, passphrase_provider=None,
                      interactive_provider=None, prefer_interactive=False,
                      mfa_code: str = "", mfa_password: str = "",
                      keep_hours: int = DEFAULT_KEEP_HOURS) -> Future:
        """建立（或复用）主连接。provider 参数只为与 SSHSession 保持同签名。

        主连接已经在跑就直接复用——不用再输码，这正是"常驻主连接"的意义。
        """
        fut = self._executor.submit(self._do_connect, mfa_code, mfa_password,
                                    keep_hours)

        def _on_done(f: Future):
            try:
                f.result()
                self.connected.emit()
            except Exception as e:      # noqa: BLE001 — 原样报给 UI
                self.connect_failed.emit(str(e))

        fut.add_done_callback(_on_done)
        return fut

    def _do_connect(self, code: str, password: str, keep_hours: int):
        if not master_alive(self.host_config):
            if not code and not password:
                # 只想复用主连接（面板重连 / 粘图的临时会话）却发现它死了：
                # 报「主连接已断开」而不是 mfa_login 的「没填动态码」
                raise MasterNotRunning(self._MASTER_GONE_MSG)
            mfa_login(self.host_config, code=code, password=password,
                      hours=keep_hours)
        self._aborted = False
        self._alive = True
        self._home = self._run("cd ~ && pwd -P").strip() or "/"

    def disconnect(self):
        """停止使用该会话。

        注意：**不关主连接** —— 它是花了一个动态码换来的，ControlPersist 会
        管它的寿命；面板的空闲看门狗需要真正关掉时调 shutdown_master()。
        """
        self._alive = False
        self._closed = True
        self.abort()
        self._executor.shutdown(wait=False)
        self._listing_executor.shutdown(wait=False, cancel_futures=True)
        self.disconnected.emit()

    def shutdown_master(self) -> bool:
        """真正关掉主连接（下次要重新输码）。"""
        return master_exit(self.host_config)

    def abort(self):
        """杀掉在跑的子进程，让卡住的传输立刻失败（取消按钮走这里）。"""
        self._aborted = True
        with self._procs_lock:
            self._abort_generation += 1
            procs = list(self._procs)
        for p in procs:
            try:
                p.kill()
            except Exception:
                logger.debug("abort: kill failed", exc_info=True)

    # ---------- 命令执行 ----------

    def _base_args(self) -> list:
        ctl = control_path_for(self.host_config)
        if not ctl:
            raise RuntimeError("ControlPath 建不出来（临时目录路径太长）")
        return [
            "ssh", "-T",
            # 绝不弹交互提示：后台线程没人能回答，弹了就是永久挂起
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"ConnectTimeout={CONNECT_TIMEOUT}",
            *ssh_keepalive_args(self.host_config),
            # 只复用已有主连接，绝不自己去建（建了也过不了 MFA）
            "-o", "ControlMaster=no",
            "-o", f"ControlPath={ctl}",
            # 主连接死了 OpenSSH 会**静默回落**成一次完整直连：BatchMode 只禁
            # 交互提示，agent 里的公钥仍会逐个试——正是把堡垒机 MaxAuthTries
            # 打满/被限速的场景。把所有认证方式关掉，回落连接零尝试即失败。
            "-o", "PubkeyAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no",
            "-o", "PasswordAuthentication=no",
        ]

    _MASTER_GONE_MSG = "主连接已断开（connection lost）——请重新 MFA 登录"

    def _spawn(self, remote_cmd: str, stdin=subprocess.DEVNULL,
               stdout=subprocess.PIPE) -> subprocess.Popen:
        check_transfer_cancelled()
        ctl = control_path_for(self.host_config)
        if not ctl or not os.path.exists(ctl):
            # 套接字都没了就别起 ssh：省一次握手，也不给回落直连任何机会。
            # 文案含 "connection lost"，面板据此走「重连」提示。
            raise MasterNotRunning(self._MASTER_GONE_MSG)
        args = self._base_args() + [ssh_target(self.host_config), remote_cmd]
        with self._procs_lock:
            generation = getattr(self._operation, 'generation', self._abort_generation)
            if self._closed or generation != self._abort_generation:
                raise TransferCancelledError()
            proc = subprocess.Popen(args, stdin=stdin, stdout=stdout,
                                    stderr=subprocess.PIPE)
            proc._stellar_generation = generation
            self._procs.add(proc)
        return proc

    def _reap(self, proc: subprocess.Popen):
        with self._procs_lock:
            self._procs.discard(proc)

    @staticmethod
    def _explain(stderr: str, returncode: Optional[int] = None) -> str:
        """把 ssh 的报错翻译成用户能行动的说法。

        returncode 是区分「ssh 自己失败」与「远端命令失败」的唯一可靠依据：
        ssh 连接/认证层错误固定退出 255，远端命令的退出码原样透传（1/2…）。
        以前只要 stderr 含 "permission denied" 就报"主连接已断开"，远端目录
        无写权限做 mkdir/rm 也会逼用户重输动态码。
        """
        low = (stderr or "").lower()
        if ("control socket connect" in low or "no such file or directory" in low
                and "controlpath" in low) or "connection refused" in low:
            return "主连接已断开（connection lost）——请重新 MFA 登录"
        if "permission denied" in low and returncode == 255:
            return ("主连接已断开（connection lost）：ssh 又要认证了，"
                    "请重新 MFA 登录")
        return (stderr or "").strip()

    def _run(self, remote_cmd: str, timeout: int = CMD_TIMEOUT) -> str:
        if getattr(self._operation, 'listing', False):
            return self._run_command(remote_cmd, timeout)
        with self._lock:
            try:
                return self._run_command(remote_cmd, timeout)
            except _ChannelUnavailable:
                # A listing can win the final slot between two transfer
                # commands. Rejection happens before the command runs.
                self._serial_listing.set()
                with self._listing_lock:
                    return self._run_command(remote_cmd, timeout)

    def _run_command(self, remote_cmd, timeout):
        proc = self._spawn(remote_cmd)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise RuntimeError(f"远端命令超时: {remote_cmd[:60]}")
        finally:
            self._reap(proc)
        if proc.returncode != 0:
            detail = (err or b'').decode('utf-8', 'replace')
            if proc.returncode == 255 and 'session open refused by peer' in detail.lower():
                raise _ChannelUnavailable(detail)
            msg = self._explain(detail, proc.returncode)
            raise RuntimeError(msg or f"远端命令失败 (exit {proc.returncode})")
        return (out or b"").decode("utf-8", "replace")

    def submit(self, fn: Callable, *args, **kwargs) -> Future:
        return self._submit(self._executor, fn, *args, **kwargs)

    def _submit(self, executor, fn, *args, **kwargs) -> Future:
        generation = self._abort_generation
        def run():
            if self._closed or generation != self._abort_generation:
                raise TransferCancelledError()
            previous = getattr(self._operation, 'generation', None)
            self._operation.generation = generation
            try:
                return fn(*args, **kwargs)
            finally:
                if previous is None:
                    del self._operation.generation
                else:
                    self._operation.generation = previous
        return executor.submit(run)

    def submit_listing(self, path, use_cache=True, *, outdated=None):
        def list_if_current():
            if outdated and outdated():
                return []
            return self.listdir(path, use_cache)

        def browse():
            with self._listing_lock:
                if not self._serial_listing.is_set():
                    self._operation.listing = True
                    try:
                        return list_if_current()
                    except _ChannelUnavailable:
                        self._serial_listing.set()
                    finally:
                        del self._operation.listing
            return self.submit(list_if_current).result()

        return self._submit(self._listing_executor, browse)

    def _cancel_check(self, proc, *, task_cancellable=lambda: True):
        generation = getattr(proc, '_stellar_generation', self._abort_generation)
        return lambda: (self._closed or generation != self._abort_generation
                        or (task_cancellable() and transfer_cancelled()))

    # ---------- 缓存 ----------

    @staticmethod
    def _parent(path: str) -> str:
        return posixpath.dirname(path.rstrip("/")) or "/"

    def invalidate_cache(self, path: Optional[str] = None):
        with self._cache_lock:
            self._cache_revision += 1
            if path is None:
                self._listdir_cache.clear()
            else:
                self._listdir_cache.pop(path, None)

    def home(self) -> str:
        return self._home or "/"

    # ---------- 文件操作 ----------

    def listdir(self, path: str, use_cache: bool = True) -> list[RemoteEntry]:
        with self._cache_lock:
            revision = self._cache_revision
            cached = self._listdir_cache.get(path) if use_cache else None
        if cached and (time.time() - cached[0]) < self._cache_ttl:
            return list(cached[1])
        out = self._run(
            f"cd -P -- {_qpath(path)} && "
            r"""printf '%s\0' "$PWD" && """
            f"{{ LC_ALL=C ls -lA --time-style=+%s . 2>/dev/null "
            f"|| LC_ALL=C ls -lAD '%s' . 2>/dev/null || LC_ALL=C ls -lA . ; }} && "
            r"printf '\0' && find . ! -name . -prune -print0 && printf '\0'", timeout=90)
        # ls provides inexpensive bulk metadata. Only the NUL-delimited listing
        # can distinguish leading spaces, newlines and arrows in actual filenames.
        parts = out.split("\0", 2)
        if len(parts) != 3 or not parts[0].startswith("/"):
            raise RuntimeError(f"Incomplete directory listing: {path}")
        abs_path, metadata, names = parts
        if names != "\0" and not names.endswith("\0\0"):
            raise RuntimeError(f"Incomplete directory listing: {path}")
        raw_names = names.split("\0")[:-2]
        by_name = {}
        for entry in parse_ls_output(metadata, abs_path):
            # Two display lines can collapse to the same name; stat either spelling directly.
            by_name[entry.name] = None if entry.name in by_name else entry
        entries = []
        for relative in raw_names:
            if not relative.startswith("./") or "/" in relative[2:] or not relative[2:]:
                raise RuntimeError(f"Invalid directory listing: {path}")
            name = relative[2:]
            entry = by_name.get(name)
            if entry is None:
                entry = self.stat(posixpath.join(abs_path, name))
                if entry.is_link:
                    entry.is_dir = False
            entries.append(entry)
        entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        with self._cache_lock:
            if revision == self._cache_revision:
                self._listdir_cache[path] = (time.time(), entries)
        return list(entries)

    def stat(self, path: str, *, follow_symlinks=True) -> RemoteEntry:
        # -L 必须有：软链上 ls -ld 报的是链接本身的大小（= 目标路径的字符数），
        # 拿它当分母算进度会算错。[ -d ] / [ -e ] 本来就跟随软链，口径才一致。
        # 首行形如 "dir" / "file link" / "none"：[ -L ] 不跟随软链，把链接
        # 身份附在同一行上报（与 paramiko 后端 stat 的 is_link 口径一致）。
        q = _qpath(path)
        ls_options = '-ldnL' if follow_symlinks else '-ldn'
        out = self._run(
            f"if [ -d {q} ]; then k=dir; "
            f"elif [ -e {q} ]; then k=file; else k=none; fi; "
            f"if [ -L {q} ]; then echo \"$k link\"; else echo \"$k\"; fi; "
            f"LC_ALL=C ls {ls_options} --time-style=+%s -- {q} 2>/dev/null || "
            f"LC_ALL=C ls {ls_options} -D '%s' -- {q} 2>/dev/null || LC_ALL=C ls {ls_options} -- {q} || true")
        lines = out.split("\n")
        head = (lines[0] or "").split()
        kind = head[0] if head else ""
        is_link = "link" in head[1:]
        if kind == "none" and not is_link:
            raise FileNotFoundError(f"远端路径不存在: {path}")
        parent = self._parent(path)
        name = posixpath.basename(path.rstrip("/")) or path
        parsed = parse_ls_output("\n".join(lines[1:]), parent)
        if kind == "file" and not parsed:
            raise RuntimeError(t("remote.download_size_unknown", name=path))
        size = parsed[0].size if parsed else 0
        mtime = parsed[0].mtime if parsed else 0.0
        return RemoteEntry(name=name, path=path, is_dir=(kind == 'dir' and (follow_symlinks or not is_link)),
                           is_link=is_link, size=size, mtime=mtime)

    def copy_regular_file_mode(self, source, destination):
        src = _qpath(source)
        dst = _qpath(destination)
        self._run(f'if [ ! -L {src} ] && [ -f {src} ] && [ ! -L {dst} ] && [ -f {dst} ]; then '
                  f'mode=$(stat -c %a -- {src} 2>/dev/null || stat -f %Lp {src}) || exit 1; '
                  f'chmod "$mode" {dst}; fi')

    def read_file(self, path: str, max_bytes: int = 5 * 1024 * 1024) -> bytes:
        if not isinstance(max_bytes, int) or max_bytes < 0:
            raise ValueError('max_bytes must be a nonnegative integer')
        st = self.stat(path)
        if st.size and st.size > max_bytes:
            raise ValueError(f"file too large ({st.size} bytes, limit {max_bytes})")
        with self._lock:
            proc = self._spawn(f"head -c {max_bytes + 1} -- {_qpath(path)}")
            try:
                out, err = proc.communicate(timeout=CMD_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise RuntimeError(f"远端读取超时: {path}")
            finally:
                self._reap(proc)
        if proc.returncode != 0:
            raise RuntimeError(self._explain((err or b"").decode("utf-8", "replace"), proc.returncode))
        if out is not None and len(out) > max_bytes:
            raise ValueError(f"file too large (limit {max_bytes} bytes)")
        return out or b""

    def create_unique(self, parent: str, base: str, directory: bool, *, mode=None) -> str:
        # For files, link a private empty inode into the parent directory. Giving
        # ln the parent as its destination makes even a directory-name collision
        # fail without following a symlink or placing a file inside that directory.
        setup = "" if directory else """
stage=$(mktemp -d .stellar-create.XXXXXXXX) || exit 1
trap 'rm -rf -- "$stage"' EXIT
"""
        mode_option = '' if mode is None else f'-m {mode:o} '
        create = (f'mkdir {mode_option}-- "$name"' if directory else
                  'touch -- "$stage/$name" && ln -- "$stage/$name" .')
        command = f'''cd {_qpath(parent)} || exit 1
base={_q(base)}
{setup}
number=1
name=$base
while :; do
    if [ ! -e "$name" ] && [ ! -L "$name" ]; then
        if {create}; then printf '%s' "$name"; exit 0; fi
        [ -e "$name" ] || [ -L "$name" ] || exit 1
    fi
    number=$((number + 1))
    name=$base$number
done'''
        name = self._run("sh -c " + _q(command))
        self.invalidate_cache(parent)
        return posixpath.join(parent, name)

    def write_file(self, path: str, content: bytes):
        with self._lock:
            proc = self._spawn(f"cat > {_qpath(path)}", stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL)
            try:
                _out, err = proc.communicate(input=content, timeout=CMD_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise RuntimeError(f"远端写入超时: {path}")
            finally:
                self._reap(proc)
        if proc.returncode != 0:
            raise RuntimeError(self._explain((err or b"").decode("utf-8", "replace"), proc.returncode))
        self.invalidate_cache(self._parent(path))

    def mkdir(self, path: str):
        self._run(f"mkdir -p -- {_qpath(path)}")
        self.invalidate_cache(self._parent(path))

    def rmdir(self, path: str):
        self._run(f"rmdir -- {_qpath(path)}")
        self.invalidate_cache(self._parent(path))
        self.invalidate_cache(path)

    def remove(self, path: str):
        self._run(f"rm -f -- {_qpath(path)}")
        self.invalidate_cache(self._parent(path))

    def remove_tree(self, path: str):
        self._run(f"rm -rf -- {_qpath(path)}", timeout=300)
        self.invalidate_cache(self._parent(path))
        self.invalidate_cache(path)

    def rename(self, old: str, new: str):
        # BSD mv has no -T. On macOS call the native exclusive rename via the
        # system JavaScript bridge so a directory can never become a container.
        darwin_rename = """
ObjC.bindFunction("renamex_np", ["int", ["string", "string", "unsigned int"]]);
function run(paths) {
    if ($.renamex_np(paths[0], paths[1], 4) !== 0)  // RENAME_EXCL
        throw Error("renamex_np failed");
}
"""
        command = f'''old={_qpath(old)}
new={_qpath(new)}
occupied() {{ [ -e "$new" ] || [ -L "$new" ]; }}
source_exists() {{ [ -e "$old" ] || [ -L "$old" ]; }}
if ! source_exists; then ls -d -- "$old" >&2; exit 1; fi
if occupied; then printf exists; exit 0; fi
if [ "$(uname -s)" = Darwin ]; then
    /usr/bin/osascript -l JavaScript -e {_q(darwin_rename)} -- "$old" "$new"
else
    mv -nT -- "$old" "$new"
fi
status=$?
# Some mv implementations report success when -n skips an existing target.
if source_exists && occupied; then
    printf exists; exit 0
fi
exit "$status"'''
        if self._run("sh -c " + _q(command)).strip() == "exists":
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), new)
        self.invalidate_cache(self._parent(old))
        self.invalidate_cache(self._parent(new))
        self.invalidate_cache(old)

    # ---------- 传输 ----------
    # 单文件走 `ssh + cat` 而不是 scp：OpenSSH 9 起 scp 默认改用 SFTP 协议，
    # 远端路径不再交给远端 shell 解析——我们加的引号会被当成文件名的一部分，
    # 传出个真带引号的文件名还不报错。cat 的引号规则由我们自己定，新旧
    # OpenSSH 行为一致，也照样复用主连接。

    def download(self, remote_path: str, local_path: str):
        self.download_with_progress(remote_path, local_path, None)

    def download_with_progress(self, remote_path: str, local_path: str,
                               progress_cb=None):
        def remote_attributes():
            entry = self.stat(remote_path)
            return SimpleNamespace(st_size=entry.size, st_mtime=entry.mtime)

        initial = remote_attributes()
        total = initial.st_size
        with verified_download_writer(local_path, remote_path, initial, remote_attributes) as fh:
            with self._lock:
                proc = self._spawn(f"cat -- {_qpath(remote_path)}")
                done = 0
                try:
                    with ProcessPipeIO(proc, timeout=CMD_TIMEOUT,
                                       cancelled=self._cancel_check(proc)) as pipes:
                        while True:
                            chunk = pipes.read(_CHUNK)
                            if not chunk:
                                break
                            fh.write(chunk)
                            done += len(chunk)
                            if progress_cb is not None:
                                progress_cb(done, total)
                        err = pipes.finish()
                        if proc.returncode != 0:
                            raise RuntimeError(self._explain(err, proc.returncode)
                                               or f"下载失败 (exit {proc.returncode})")
                finally:
                    self._reap(proc)
        return initial

    def upload(self, local_path: str, remote_path: str):
        self.upload_with_progress(local_path, remote_path, None)

    def upload_for_edit(self, local_path, remote_path, expected_hash):
        return self.upload_with_progress(local_path, remote_path,
                                         expected_hash=expected_hash)

    def upload_with_progress(self, local_path: str, remote_path: str,
                             progress_cb=None, *, expected_hash=None):
        total = os.path.getsize(local_path)
        tmp_remote = posixpath.join(posixpath.dirname(remote_path) or '.',
                                    f".stellar-upload-{uuid.uuid4().hex}.part")
        desired = file_sha256(local_path) if expected_hash is not None else None
        command = atomic_upload_command(_qpath(remote_path), _qpath(tmp_remote),
                                        expected_hash, desired, size=total)
        with self._lock:
            # 先落 .part 再改名（半成品不会被别人看见），但两步放进**同一条**
            # 远端命令：每多一条 ssh 就多一次进程启动，批量上传时这笔开销很实在
            proc = self._spawn(
                command,
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
            done = 0
            committing = False
            try:
                cancelled = self._cancel_check(proc, task_cancellable=lambda: not committing)
                with ProcessPipeIO(proc, timeout=CMD_TIMEOUT, cancelled=cancelled) as pipes:
                    with open(local_path, "rb") as fh:
                        while done < total:
                            chunk = fh.read(min(_CHUNK, total - done))
                            if not chunk:
                                raise OSError(f'Upload source size changed: {local_path}')
                            pipes.write(chunk)
                            done += len(chunk)
                            if progress_cb is not None:
                                progress_cb(done, total)
                        if fh.read(1):
                            raise OSError(f'Upload source size changed: {local_path}')
                    check_transfer_cancelled()
                    committing = True
                    pipes.write(b'.')
                    err = pipes.finish()
            finally:
                self._reap(proc)
        if proc.returncode != 0:
            if 'STELLAR_EDIT_CONFLICT' in err:
                raise RemoteFileConflictError()
            # 远端 trap 只清理成功独占创建的文件，碰撞失败不能删别人的文件。
            raise RuntimeError(self._explain(err, proc.returncode) or f"上传失败 (exit {proc.returncode})")
        self.invalidate_cache(self._parent(remote_path))

    def remote_has_tar(self) -> bool:
        if self._remote_has_tar is not None:
            return self._remote_has_tar
        try:
            self._run("command -v tar", timeout=20)
            self._remote_has_tar = True
        except Exception:
            self._remote_has_tar = False
        return self._remote_has_tar

    def remote_has_gzip(self) -> bool:
        """远端有没有 gzip —— 有就把 tar 流压着传（文本能省 5-10 倍字节）。"""
        if self._remote_has_gzip is not None:
            return self._remote_has_gzip
        try:
            self._run("command -v gzip", timeout=20)
            self._remote_has_gzip = True
        except Exception:
            self._remote_has_gzip = False
        return self._remote_has_gzip

    def upload_dir_tar(self, local_dir: str, remote_dir: str,
                       total_bytes: int = 0, progress_cb=None):
        """整目录上传快路径：本地打 tar 流 → 主连接 → 远端解包。

        逐文件上传每个文件都要起一条 ssh 进程，几百个小文件能拖上几分钟；
        tar 流没有按文件的往返，通常快 1-2 个数量级。
        """
        self._stream_tar(remote_dir,
                         lambda tf, _note: tf.add(local_dir, arcname="."),
                         total_bytes, progress_cb,
                         compress=self.remote_has_gzip())

    def upload_files_tar(self, local_paths: list, remote_dir: str,
                         total_bytes: int = 0, progress_cb=None,
                         should_stop=None, *, should_include=None, on_item_error=None) -> list:
        """一批文件/目录打成一条 tar 流上传（arcname 取 basename）。

        返回读不了的条目 [(路径, 原因)] —— 单个坏文件不该让整批失败。

        should_stop()：每个文件开始前问一次，True 就在**两个文件之间**停下来
        正常收尾，远端解出来的都是完整文件（用户点「取消」走这条，而不是把
        连接掐断留半截文件）。签名必须与 ssh_session.SSHSession 完全一致 ——
        面板是按同一套接口调两个后端的。
        """
        skipped = []

        def add_entries(archive, note_raw):
            _add_tar_upload_entries(archive, note_raw, local_paths, skipped,
                                    should_stop, should_include, on_item_error)

        self._stream_tar(remote_dir, add_entries, total_bytes, progress_cb,
                         compress=_worth_compressing(local_paths)
                         and self.remote_has_gzip())
        return skipped

    def _stream_tar(self, remote_dir: str, add_entries, total_bytes: int = 0,
                    progress_cb=None, compress: bool = False):
        """把 add_entries 塞进 tarfile 的内容经主连接灌给远端 tar 解包。

        用 Python 的 tarfile 而不是本机 tar 命令：进度按真实送出的字节算，
        入口既可以是"一个目录"也可以是"一批路径"，也不用要求本机装 tar。
        """
        q_remote = _qpath(remote_dir)
        with self._lock:
            flags = "-xzpf" if compress else "-xpf"
            proc = self._spawn(
                f"mkdir -p {q_remote} && tar {flags} - -C {q_remote}",
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
            sent = {"n": 0}
            # 压缩后线上字节 ≠ 文件字节，进度按原始字节算（否则条子提前
            # 跑满、逐文件定位全错）
            raw = {"n": 0, "used": False}

            def note_raw(n):
                raw["used"] = True
                raw["n"] += n
                if progress_cb is not None:
                    done = raw["n"]
                    if total_bytes:
                        done = min(done, total_bytes)
                    progress_cb(done, total_bytes)

            class _StdinWriter:
                """tarfile 的写出 → ssh stdin，顺带计数/回调。"""

                def write(self, data):
                    pipes.write(data)
                    sent["n"] += len(data)
                    if progress_cb is not None and not raw["used"]:
                        done = sent["n"]
                        if total_bytes:
                            done = min(done, total_bytes)
                        progress_cb(done, total_bytes)
                    return len(data)

                def flush(self):
                    pass

            try:
                with ProcessPipeIO(proc, timeout=600,
                                   cancelled=self._cancel_check(proc)) as pipes:
                    _write_upload_tar(_StdinWriter(), compress, add_entries, note_raw)
                    err = pipes.finish()
            finally:
                self._reap(proc)
        if proc.returncode != 0:
            raise RuntimeError(self._explain(err, proc.returncode)
                               or f"上传失败 (exit {proc.returncode})")
        self.invalidate_cache(remote_dir)
        self.invalidate_cache(self._parent(remote_dir))


__all__ = [
    "ControlMasterSession", "MasterNotRunning", "FORWARD_TYPES",
    "control_path_for", "forward_apply", "forward_args", "forward_label",
    "is_supported", "local_port_busy", "mfa_login", "master_alive",
    "master_exit", "master_pid", "master_riders", "master_socket_exists",
    "parse_ls_output", "ssh_target", "who_holds_port",
]
