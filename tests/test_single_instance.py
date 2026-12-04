"""单实例 IPC 守卫（Linux/Windows 右键菜单并入现有实例，不起孤立进程）

server name 的用户 + 数据目录隔离是关键逻辑；IPC 往返用子进程做真测试，
避免与 suite 里已存在的 QApplication 单例冲突。
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestServerName(unittest.TestCase):
    def test_stable_and_has_uid(self):
        n1 = app_mod._single_instance_server_name()
        n2 = app_mod._single_instance_server_name()
        self.assertEqual(n1, n2)
        self.assertTrue(n1.startswith("stellar-smart-terminal-"))

    def test_different_data_dir_different_name(self):
        import utils
        orig = utils.get_data_dir
        try:
            utils.get_data_dir = lambda: Path("/tmp/aaa")
            a = app_mod._single_instance_server_name()
            utils.get_data_dir = lambda: Path("/tmp/bbb")
            b = app_mod._single_instance_server_name()
        finally:
            utils.get_data_dir = orig
        self.assertNotEqual(a, b)  # 不同数据目录 → 不同实例，不会误并入


_HARNESS = r'''
import os, sys
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, %r)
from PyQt6.QtCore import QTimer
from PyQt6.QtNetwork import QLocalSocket
import app as app_mod

primary = app_mod.SmartTerminalApplication([])
if sys.platform == "darwin":
    from window_navigator import navigator_process_marker
    marker = navigator_process_marker(os.getpid())
    assert marker.attach(marker.AccessMode.ReadOnly), "instance invisible before opening a navigator"
    marker.detach()
received = []
# 事件驱动：收到即退，消除固定定时在慢机（Windows CI 命名管道）上的竞态
def _on_dir(p):
    received.append(p)
    primary.quit()
primary._open_dir = _on_dir
assert primary.start_single_instance_server(), "listen failed"
name = app_mod._single_instance_server_name()
target = os.path.expanduser("~")

def forward():
    s = QLocalSocket()
    # 命名管道可能尚未就绪，重试几次连接
    for _ in range(20):
        s.connectToServer(name)
        if s.waitForConnected(500):
            break
        s.abort()
    else:
        return  # 连不上就让兜底定时退出，received 为空 → 断言失败可诊断
    s.write((target + "\n").encode()); s.waitForBytesWritten(2000); s.flush()
    s.waitForDisconnected(500)

QTimer.singleShot(100, forward)
QTimer.singleShot(8000, primary.quit)  # 兜底：正常路径早已由 _on_dir 退出
primary.exec()
assert received == [target], "primary did not receive: %%r" %% received
# 无主实例时转发返回 False
from PyQt6.QtNetwork import QLocalServer
QLocalServer.removeServer(name)
assert primary.try_forward_to_primary("/tmp") is False, "should be False w/o primary"
print("OK")
''' % REPO


@unittest.skipIf(sys.platform == "win32", reason=(
    "同进程内 server+client 共用一个事件循环、客户端阻塞式 waitForX 会卡住"
    "服务端 accept——Windows 命名管道下不成立（mac/Linux 的 waitForX 会顺带"
    "转事件循环故可过）。这是本测试把两端塞进一个进程的人为构造，生产里两端"
    "是独立进程（真机双进程已在 mac 验证）。Windows 的真实跨进程 IPC 由同款"
    "跨平台 QLocalServer/Socket 保证，需真机验证一次。"))
class TestIpcRoundtrip(unittest.TestCase):
    def test_primary_receives_forwarded_dir(self):
        env = dict(os.environ)
        # 隔离数据目录，别碰真实配置
        import tempfile
        env["STELLAR_DATA_DIR"] = tempfile.mkdtemp(prefix="si_test_")
        plugin = ("/opt/anaconda3/lib/python3.13/site-packages/PyQt6/"
                  "Qt6/plugins/platforms")
        if os.path.isdir(plugin):
            env.setdefault("QT_QPA_PLATFORM_PLUGIN_PATH", plugin)
        proc = subprocess.run([sys.executable, "-c", _HARNESS],
                              capture_output=True, text=True, timeout=120, env=env)
        self.assertIn("OK", proc.stdout,
                      msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")


def test_idle_client_does_not_block_fragmented_request(tmp_path):
    env = dict(os.environ, STELLAR_DATA_DIR=str(tmp_path))
    program = r"""
from pathlib import Path
from PyQt6.QtCore import QTimer
from PyQt6.QtNetwork import QLocalSocket
import app
primary = app.SmartTerminalApplication([])
assert primary.start_single_instance_server()
name = app._single_instance_server_name()
idle, sender = QLocalSocket(), QLocalSocket()
target = str(Path.cwd())
received = []
def opened(path):
    received.append((path, idle.state()))
    primary.quit()
primary._open_dir = opened
primary._focus_existing_window = lambda: received.append('unexpected focus')
def start_sender():
    sender.connectToServer(name)
def send_fragments():
    data = target.encode()
    sender.write(data[:2])
    QTimer.singleShot(30, lambda: sender.write(data[2:] + b'\n'))
idle.connected.connect(lambda: QTimer.singleShot(30, start_sender))
sender.connected.connect(send_fragments)
idle.connectToServer(name)
QTimer.singleShot(5000, primary.quit)
primary.exec()
assert received == [(target, QLocalSocket.LocalSocketState.ConnectedState)], received
"""
    subprocess.run([sys.executable, '-c', program], cwd=REPO,
                   env=env, check=True, timeout=15)


if __name__ == "__main__":
    unittest.main()
