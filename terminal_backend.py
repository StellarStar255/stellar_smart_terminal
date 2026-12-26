"""
跨平台终端后端抽象层
支持 Unix (pty/posix_spawn) 和 Windows (ConPTY passthrough via ctypes)
"""
import os
import errno
import sys
import threading
import time
from abc import ABC, abstractmethod
from typing import Optional, List, Callable

from app_logging import get_logger
from terminal_graphics import GRAPHICS_TERM_PROGRAM
from terminal_writer import TerminalWriter


def scrub_packaging_env(env: dict) -> dict:
    """清洗 PyInstaller 运行时注入/泄漏的打包环境变量，原地改并返回 env。

    打包的 app 里，PyInstaller 的 PyQt6 hook 会把 QT_PLUGIN_PATH 等指向
    bundle 内部；若原样传给内置终端的 shell，子进程里任何 Qt/Python 程序
    都会被迫加载本 app 内置的 Qt、与自身版本混载而崩溃（实测崩在
    QApplication 构造，objc 报重复类）。源码运行时这些变量若指向某个
    .app 包内或 PyInstaller 临时目录（从打包 app 的终端里启动的开发实例
    继承而来），同样是毒药，一并清掉。
    """
    frozen = bool(getattr(sys, 'frozen', False))

    def _poisoned(val: str) -> bool:
        return '.app/Contents/' in val or '_MEI' in val

    for var in ('QT_PLUGIN_PATH', 'QT_QPA_PLATFORM_PLUGIN_PATH',
                'QML_IMPORT_PATH', 'QML2_IMPORT_PATH'):
        val = env.get(var)
        if val is not None and (frozen or _poisoned(val)):
            env.pop(var, None)
    # PyInstaller bootloader 自身的记账变量，对子进程只有害处
    for var in ('_MEIPASS2', '_PYI_APPLICATION_HOME_DIR', '_PYI_ARCHIVE_FILE',
                '_PYI_PARENT_PROCESS_LEVEL', 'PYINSTALLER_RESET_ENVIRONMENT'):
        env.pop(var, None)
    if frozen:
        for var in ('TCL_LIBRARY', 'TK_LIBRARY'):
            env.pop(var, None)
    # 动态库搜索路径：bootloader 把用户原值存进 *_ORIG——有原值就恢复，
    # 冻结态下没有原值说明是 bootloader 自己设的 → 清掉
    for var in ('LD_LIBRARY_PATH', 'DYLD_LIBRARY_PATH',
                'DYLD_FRAMEWORK_PATH'):
        orig = env.pop(var + '_ORIG', None)
        if orig:
            env[var] = orig
        elif frozen:
            env.pop(var, None)
    return env

def remote_env_export_prefix() -> str:
    """拼接注入远端 shell 的 export 前缀（含结尾 '; '）。

    与本地子进程注入（各后端 start() 里的 CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN）
    保持同源：Remote 面板开 SSH 终端时，经 "export ...; exec $SHELL -l" 把
    claude 相关环境带到远端登录 shell（env 跨 exec 继承），不依赖服务端
    AcceptEnv 配置。本地显式设置的值优先跟随。
    """
    val = os.environ.get('CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN', '1')
    if val not in ('0', '1'):
        # 防御：值来自外部环境且会拼进 shell 命令，仅放行已知取值
        val = '1'
    return f'export CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN={val}; '


logger = get_logger(__name__)

# 平台检测
IS_WINDOWS = sys.platform == 'win32'


def coalesce_reads(first: bytes, wait_more, read_more, *, window: float,
                   max_bytes: int, still_running=lambda: True,
                   clock=time.monotonic) -> bytes:
    """按时间窗把陆续到达的小块攒成一块（两个后端共用的唯一实现）。

    first      已读到的第一块（非空）
    wait_more  (timeout) -> bool：timeout 秒内是否有更多数据可读
    read_more  () -> bytes：再读一块；空 = EOF
    语义：首块已达 max_bytes 直接交付；否则在 window 内反复"等→读"，累计达上限、
    窗口耗尽、EOF 或后端停止即停。等待超时逐次缩短为剩余窗口。
    """
    if len(first) >= max_bytes:
        return first
    chunks = [first]
    total = len(first)
    deadline = clock() + window
    while total < max_bytes and still_running():
        remaining = deadline - clock()
        if remaining <= 0:
            break
        if not wait_more(remaining):
            break
        try:
            more = read_more()
        except (BlockingIOError, InterruptedError):
            # select 的就绪通知不是读成功的保证。保留已读取的输出；
            # 暂时无数据/信号中断不能被 Unix 读取循环误判成 PTY 关闭。
            break
        if not more:
            break
        chunks.append(more)
        total += len(more)
    return chunks[0] if len(chunks) == 1 else b''.join(chunks)


class TerminalBackend(ABC):
    """终端后端抽象基类"""

    # 读取合并：在一个很短的时间窗内把陆续到达的小块攒成一次回调。
    # 远程(ssh)下网络把输出切成大量 ~1KB 小片，且读取线程发射是非阻塞的(不会因
    # GUI 慢而堆积)，所以必须按【时间窗】主动攒批，才能把每秒上千次 on_output
    # 降到 ~百次，缓解 GUI 线程的跨线程信号洪流/卡顿。窗口 8ms 对交互无感
    # (远小于 50ms 渲染节拍)；总量封顶避免单次喂过大。
    _READ_COALESCE_WINDOW = 0.008   # 秒
    _READ_COALESCE_MAX = 256 * 1024  # 字节

    def __init__(self):
        self.on_output: Optional[Callable[[bytes], None]] = None
        self.start_error = ""
        self.on_exit: Optional[Callable[[int], None]] = None
        self._running = False
        self._input_writer = None
        self._input_closed = False
        self._interrupt_suffix_pending = b''

    def _queue_input(self, data, create_writer):
        """调用方持写锁；Ctrl+C 取消未发送的旧输入，再优先排入新写入器。"""
        interrupt = data == b'\x03'
        suffix = getattr(self, '_interrupt_suffix_pending', b'')
        if interrupt:
            if self._input_writer is not None:
                previous = self._input_writer
                cancelled_suffix = previous.cancel_pending()
                suffix = suffix or cancelled_suffix
                self._interrupt_suffix_pending = suffix
                previous.close()
                if previous.thread.is_alive():
                    logger.warning('Could not stop pending terminal input for interrupt')
                    return False
                self._input_writer = None
            data = suffix + data
        elif suffix:
            # 上一次取消尚未完成，不能把普通字符送进未退出的括号粘贴模式。
            return False
        if self._input_writer is None:
            self._input_writer = create_writer()
        accepted = self._input_writer.write(data)
        if interrupt and accepted:
            self._interrupt_suffix_pending = b''
        return accepted

    def _pump_reads(self, read_first, wait_more, read_more,
                    clock=time.monotonic) -> bool:
        """读取循环的一次迭代：读首块 → 时间窗攒批 → 一次 on_output。

        返回 False 表示 EOF（首块为空），调用方应退出循环。两个平台的
        _read_loop 只需提供三个原语（首读 / 等更多 / 再读），攒批语义因此
        完全一致——以前只有 Unix 攒批，Windows 每次 ReadFile 直接回调。
        """
        data = read_first()
        if not data:
            return False
        payload = coalesce_reads(
            data, wait_more, read_more,
            window=self._READ_COALESCE_WINDOW,
            max_bytes=self._READ_COALESCE_MAX,
            still_running=lambda: self._running,
            clock=clock)
        callback = self.on_output
        if callback:
            callback(payload)
        return True

    @abstractmethod
    def start(self, command: List[str], cwd: Optional[str] = None,
              cols: int = 80, rows: int = 24) -> bool:
        """启动终端进程

        Args:
            command: 要执行的命令
            cwd: 工作目录
            cols: 终端列数
            rows: 终端行数

        Returns:
            是否成功启动
        """
        pass

    @abstractmethod
    def write(self, data: bytes) -> bool:
        """写入数据到终端

        Args:
            data: 要写入的字节数据

        Returns:
            是否成功写入
        """
        pass

    @abstractmethod
    def resize(self, cols: int, rows: int) -> bool:
        """调整终端大小

        Args:
            cols: 新的列数
            rows: 新的行数

        Returns:
            是否成功调整
        """
        pass

    @abstractmethod
    def stop(self) -> None:
        """停止终端进程"""
        pass

    @property
    @abstractmethod
    def is_running(self) -> bool:
        """检查进程是否在运行"""
        pass


if IS_WINDOWS:
    import ctypes
    import ctypes.wintypes as wintypes
    import subprocess

    # Windows API 常量
    PSEUDOCONSOLE_PASSTHROUGH = 0x0000008
    PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
    EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    CREATE_UNICODE_ENVIRONMENT = 0x00000400
    STARTF_USESTDHANDLES = 0x00000100
    STILL_ACTIVE = 259
    WAIT_TIMEOUT = 0x00000102
    INFINITE = 0xFFFFFFFF
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_FLAG_OVERLAPPED = 0x40000000

    # Windows API 结构体
    class COORD(ctypes.Structure):
        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

    class STARTUPINFOEX(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
            ("lpAttributeList", ctypes.c_void_p),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    # Windows API 函数
    kernel32 = ctypes.windll.kernel32

    # CreatePipe
    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),  # hReadPipe
        ctypes.POINTER(wintypes.HANDLE),  # hWritePipe
        ctypes.POINTER(SECURITY_ATTRIBUTES),  # lpPipeAttributes
        wintypes.DWORD,  # nSize
    ]
    kernel32.CreatePipe.restype = wintypes.BOOL

    # CreatePseudoConsole
    kernel32.CreatePseudoConsole.argtypes = [
        COORD,           # size
        wintypes.HANDLE, # hInput
        wintypes.HANDLE, # hOutput
        wintypes.DWORD,  # dwFlags
        ctypes.POINTER(wintypes.HANDLE),  # phPC (HPCON*)
    ]
    # Inspect the HRESULT bits ourselves: ctypes.HRESULT raises OSError
    # before start() can retry without the optional passthrough flag.
    kernel32.CreatePseudoConsole.restype = wintypes.DWORD

    # ResizePseudoConsole
    kernel32.ResizePseudoConsole.argtypes = [
        wintypes.HANDLE,  # hPC
        COORD,            # size
    ]
    kernel32.ResizePseudoConsole.restype = ctypes.HRESULT

    # ClosePseudoConsole
    kernel32.ClosePseudoConsole.argtypes = [wintypes.HANDLE]
    kernel32.ClosePseudoConsole.restype = None

    # InitializeProcThreadAttributeList
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,  # lpAttributeList
        wintypes.DWORD,   # dwAttributeCount
        wintypes.DWORD,   # dwFlags
        ctypes.POINTER(ctypes.c_size_t),  # lpSize
    ]
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL

    # UpdateProcThreadAttribute
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,   # lpAttributeList
        wintypes.DWORD,    # dwFlags
        ctypes.POINTER(wintypes.DWORD) if ctypes.sizeof(ctypes.c_void_p) == 4
            else ctypes.c_ulonglong,  # Attribute (DWORD_PTR)
        ctypes.c_void_p,   # lpValue
        ctypes.c_size_t,   # cbSize
        ctypes.c_void_p,   # lpPreviousValue
        ctypes.c_void_p,   # lpReturnSize
    ]
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL

    # CreateProcessW
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,   # lpApplicationName
        wintypes.LPWSTR,    # lpCommandLine
        ctypes.c_void_p,    # lpProcessAttributes
        ctypes.c_void_p,    # lpThreadAttributes
        wintypes.BOOL,      # bInheritHandles
        wintypes.DWORD,     # dwCreationFlags
        ctypes.c_void_p,    # lpEnvironment
        wintypes.LPCWSTR,   # lpCurrentDirectory
        ctypes.c_void_p,    # lpStartupInfo (STARTUPINFOEX*)
        ctypes.POINTER(PROCESS_INFORMATION),  # lpProcessInformation
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL

    # ReadFile / WriteFile
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = wintypes.BOOL

    # CloseHandle / GetExitCodeProcess / WaitForSingleObject
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD

    # DeleteProcThreadAttributeList
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None

    # GetLastError
    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = wintypes.DWORD

    class WindowsBackend(TerminalBackend):
        """Windows 终端后端 - 使用 ConPTY Passthrough 模式（与 Windows Terminal 相同）"""

        def __init__(self, *, managed=False):
            super().__init__()
            self._managed = managed
            self._console_lock = threading.Lock()
            self._exit_watcher = None
            self._hpc = None          # PseudoConsole handle
            self._h_process = None    # 子进程 handle
            self._h_thread = None     # 子进程主线程 handle
            self._pipe_in_write = None   # 写入管道（我们写入 → 子进程stdin）
            self._pipe_out_read = None   # 读取管道（子进程stdout → 我们读取）
            self._pipe_in_read = None    # 管道读取端（给 ConPTY）
            self._pipe_out_write = None  # 管道写入端（给 ConPTY）
            self._reader_thread: Optional[threading.Thread] = None
            self._attr_list_buf = None   # 保持 attribute list 内存存活
            # 串行化 write（同 UnixBackend）：读取线程回应答与 GUI 键入并发写
            self._write_lock = threading.Lock()

        def start(self, command: List[str], cwd: Optional[str] = None,
                  cols: int = 80, rows: int = 24) -> bool:
            if self._hpc is not None:
                return False

            try:
                # 1. 创建管道
                pipe_in_read = wintypes.HANDLE()
                pipe_in_write = wintypes.HANDLE()
                pipe_out_read = wintypes.HANDLE()
                pipe_out_write = wintypes.HANDLE()

                if not kernel32.CreatePipe(
                    ctypes.byref(pipe_in_read),
                    ctypes.byref(pipe_in_write),
                    None, 0
                ):
                    raise OSError(f"CreatePipe (input) failed: {kernel32.GetLastError()}")

                if not kernel32.CreatePipe(
                    ctypes.byref(pipe_out_read),
                    ctypes.byref(pipe_out_write),
                    None, 0
                ):
                    kernel32.CloseHandle(pipe_in_read)
                    kernel32.CloseHandle(pipe_in_write)
                    raise OSError(f"CreatePipe (output) failed: {kernel32.GetLastError()}")

                self._pipe_in_read = pipe_in_read.value
                self._pipe_in_write = pipe_in_write.value
                self._pipe_out_read = pipe_out_read.value
                self._pipe_out_write = pipe_out_write.value

                # 2. 创建 PseudoConsole（使用 PASSTHROUGH 标志）
                size = COORD(cols, rows)
                hpc = wintypes.HANDLE()
                hr = kernel32.CreatePseudoConsole(
                    size,
                    wintypes.HANDLE(self._pipe_in_read),
                    wintypes.HANDLE(self._pipe_out_write),
                    PSEUDOCONSOLE_PASSTHROUGH,
                    ctypes.byref(hpc),
                )
                if hr == 0:
                    logger.info("[WindowsBackend] *** ConPTY PASSTHROUGH mode enabled ***")
                else:
                    # Passthrough 不可用，回退到普通模式
                    logger.warning(f"[WindowsBackend] *** Passthrough FAILED (hr=0x{hr:08x}), falling back to normal ConPTY ***")
                    hr = kernel32.CreatePseudoConsole(
                        size,
                        wintypes.HANDLE(self._pipe_in_read),
                        wintypes.HANDLE(self._pipe_out_write),
                        0,  # 无特殊标志
                        ctypes.byref(hpc),
                    )
                    if hr != 0:
                        raise OSError(f"CreatePseudoConsole failed: HRESULT 0x{hr:08x}")
                    logger.info("[WindowsBackend] Normal ConPTY mode (no passthrough)")

                self._hpc = hpc.value

                # 3. 初始化进程线程属性列表
                attr_size = ctypes.c_size_t(0)
                kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))

                attr_list_buf = (ctypes.c_byte * attr_size.value)()
                if not kernel32.InitializeProcThreadAttributeList(
                    attr_list_buf, 1, 0, ctypes.byref(attr_size)
                ):
                    raise OSError(f"InitializeProcThreadAttributeList failed: {kernel32.GetLastError()}")
                self._attr_list_buf = attr_list_buf

                # 4. 设置 PSEUDOCONSOLE 属性
                if not kernel32.UpdateProcThreadAttribute(
                    attr_list_buf,
                    0,
                    PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                    self._hpc,
                    ctypes.sizeof(wintypes.HANDLE),
                    None,
                    None,
                ):
                    raise OSError(f"UpdateProcThreadAttribute failed: {kernel32.GetLastError()}")

                # 5. 构建命令字符串
                if len(command) == 1:
                    cmd_str = command[0]
                else:
                    cmd_str = subprocess.list2cmdline(command)

                # 设置工作目录
                if cwd is None:
                    cwd = os.getcwd()

                # 6. 构建环境变量块（Unicode）
                env = scrub_packaging_env(os.environ.copy())
                # 显式设置终端类型和能力标识。
                # 在 Windows 上，Node.js CLI 工具（如 Claude Code/Ink）会检查多个
                # 环境变量来判断终端是否支持 Unicode、颜色、交互式渲染等。
                # 缺少这些变量会导致回退到精简布局（无 box-drawing 边框）。
                env['TERM'] = 'xterm-256color'
                env['COLORTERM'] = 'truecolor'
                env['FORCE_COLOR'] = '3'        # 强制 24-bit 颜色支持
                env['TERM_PROGRAM'] = 'vscode'   # 标识为已知支持完整渲染的终端
                env['TERM_PROGRAM_VERSION'] = '1.96.0'
                # 同 UnixBackend：禁用 Claude Code 的备用屏幕模式，让输出走
                # 终端本地 scrollback，跨页拖选复制才可用（详见 Unix 分支注释）
                env.setdefault('CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN', '1')
                # Smart Terminal 自身标识（与 macOS 通知点击跳转配合使用）
                env['SMART_TERMINAL'] = '1'
                env['SMART_TERMINAL_PID'] = str(os.getpid())
                if 'WT_SESSION' not in env:
                    import uuid
                    env['WT_SESSION'] = str(uuid.uuid4())
                env_block = '\0'.join(f'{k}={v}' for k, v in env.items()) + '\0\0'

                # 7. 创建进程
                si = STARTUPINFOEX()
                si.cb = ctypes.sizeof(STARTUPINFOEX)
                # Let ConPTY supply the child's standard handles even when the
                # terminal itself was launched with redirected standard I/O.
                si.dwFlags = STARTF_USESTDHANDLES
                si.lpAttributeList = ctypes.cast(attr_list_buf, ctypes.c_void_p).value

                pi = PROCESS_INFORMATION()

                cmd_buf = ctypes.create_unicode_buffer(cmd_str)
                env_buf = ctypes.create_unicode_buffer(env_block)

                if not kernel32.CreateProcessW(
                    None,           # lpApplicationName
                    cmd_buf,        # lpCommandLine
                    None,           # lpProcessAttributes
                    None,           # lpThreadAttributes
                    False,          # bInheritHandles
                    EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
                    env_buf,        # lpEnvironment
                    cwd,            # lpCurrentDirectory
                    ctypes.byref(si),
                    ctypes.byref(pi),
                ):
                    raise OSError(f"CreateProcessW failed: {kernel32.GetLastError()}")

                self._child_pid = pi.dwProcessId
                self._h_process = pi.hProcess
                self._h_thread = pi.hThread

                # 清理属性列表（进程已创建，不再需要）
                kernel32.DeleteProcThreadAttributeList(attr_list_buf)
                # 置空，防止 _cleanup() 再次释放同一列表（重复释放未定义/不安全）
                self._attr_list_buf = None

                # 关闭 ConPTY 端的管道端（我们不直接使用这些）
                kernel32.CloseHandle(wintypes.HANDLE(self._pipe_in_read))
                self._pipe_in_read = None
                kernel32.CloseHandle(wintypes.HANDLE(self._pipe_out_write))
                self._pipe_out_write = None

                self._running = True
                self._input_closed = False

                # 启动读取线程
                self._reader_thread = threading.Thread(
                    target=self._read_loop,
                    daemon=True
                )
                self._reader_thread.start()
                if self._managed or os.path.basename(command[0]).lower() in ('ssh', 'ssh.exe'):
                    # ConPTY can keep the output pipe open after the process
                    # exits. Detached hosts have no GUI to notice that exit.
                    # Close in parallel while the reader drains final output.
                    self._exit_watcher = threading.Thread(target=self._watch_process_exit, daemon=True)
                    self._exit_watcher.start()

                return True

            except Exception as e:
                self.start_error = str(e)
                logger.error(f"[WindowsBackend] Error starting process: {e}")
                import traceback
                traceback.print_exc()
                self._cleanup()
                return False

        def _watch_process_exit(self):
            handle = wintypes.HANDLE(self._h_process)
            while self._running:
                result = kernel32.WaitForSingleObject(handle, 200)
                if result == 0:
                    self._close_console()
                    return
                if result != 258:  # WAIT_TIMEOUT
                    return

        def _close_console(self):
            with self._console_lock:
                console, self._hpc = self._hpc, None
            if console is not None:
                kernel32.ClosePseudoConsole(wintypes.HANDLE(console))

        def _read_pipe_once(self) -> bytes:
            """阻塞读一块；管道关闭（进程退出）或出错返回 b''。"""
            buf_size = 65536
            buf = ctypes.create_string_buffer(buf_size)
            bytes_read = wintypes.DWORD(0)
            success = kernel32.ReadFile(
                wintypes.HANDLE(self._pipe_out_read),
                buf,
                buf_size,
                ctypes.byref(bytes_read),
                None,
            )
            if not success:
                return b''
            return buf.raw[:bytes_read.value]

        def _pipe_has_data(self, timeout: float) -> bool:
            """timeout 秒内管道里是否有数据（PeekNamedPipe 非阻塞探测 + 短睡）。

            ReadFile 没有超时，攒批的"等更多"只能靠探测；探测失败（管道已关）
            返回 True 让紧接着的 ReadFile 去发现 EOF。
            """
            deadline = time.monotonic() + max(0.0, timeout)
            avail = wintypes.DWORD(0)
            while True:
                ok = kernel32.PeekNamedPipe(
                    wintypes.HANDLE(self._pipe_out_read), None, 0, None,
                    ctypes.byref(avail), None)
                if not ok or avail.value > 0:
                    return True
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.001)

        def _read_loop(self):
            """后台读取循环 - 从 ConPTY 输出管道读取（攒批逻辑在基类 _pump_reads）"""
            while self._running and self._pipe_out_read is not None:
                try:
                    if not self._pump_reads(self._read_pipe_once,
                                            self._pipe_has_data,
                                            self._read_pipe_once):
                        # 管道关闭（进程退出）
                        break
                except Exception as e:
                    if self._running:
                        logger.warning(f"[WindowsBackend] Read error: {e}")
                    break

            # 进程结束处理
            # 注意：先捕获回调引用，避免与 stop() 的竞争条件
            # stop() 可能在另一个线程中将 on_exit 设为 None
            if self._running:
                self._running = False
                exit_code = self._get_exit_code()
                exit_callback = self.on_exit  # 捕获回调引用
                if exit_callback:
                    exit_callback(exit_code)

        def _get_exit_code(self) -> int:
            """获取子进程退出码"""
            if self._h_process is None:
                return -1
            code = wintypes.DWORD(0)
            kernel32.GetExitCodeProcess(
                wintypes.HANDLE(self._h_process),
                ctypes.byref(code)
            )
            return code.value

        def write(self, data: bytes) -> bool:
            with self._write_lock:
                if self._pipe_in_write is None or self._input_closed:
                    return False
                try:
                    return self._queue_input(
                        data, lambda: TerminalWriter.for_windows_pipe(self._pipe_in_write))
                except OSError:
                    logger.warning('Could not queue terminal input', exc_info=True)
                    return False

        def resize(self, cols: int, rows: int) -> bool:
            if self._hpc is None:
                return False
            try:
                size = COORD(cols, rows)
                hr = kernel32.ResizePseudoConsole(
                    wintypes.HANDLE(self._hpc), size
                )
                return hr == 0
            except Exception as e:
                logger.warning(f"[WindowsBackend] Resize error: {e}")
                return False

        def stop(self) -> None:
            self._running = False

            # 清理回调引用（打破循环引用）
            self.on_output = None
            self.on_exit = None

            self._cleanup()

        def _cleanup(self):
            """清理所有资源"""
            with self._write_lock:
                self._input_closed = True
                if self._input_writer is not None:
                    self._input_writer.close()
                    self._input_writer = None
            self._close_console()
            if self._exit_watcher is not None:
                self._exit_watcher.join()
                self._exit_watcher = None

            # 等待读取线程退出
            if self._reader_thread is not None:
                self._reader_thread.join(timeout=3.0)
                self._reader_thread = None

            # 关闭管道
            for pipe_attr in ('_pipe_in_write', '_pipe_in_read',
                              '_pipe_out_read', '_pipe_out_write'):
                handle = getattr(self, pipe_attr, None)
                if handle is not None:
                    try:
                        kernel32.CloseHandle(wintypes.HANDLE(handle))
                    except Exception:
                        logger.debug("_cleanup: suppressed exception", exc_info=True)
                    setattr(self, pipe_attr, None)

            # 关闭进程和线程 handles
            if self._h_thread is not None:
                try:
                    kernel32.CloseHandle(wintypes.HANDLE(self._h_thread))
                except Exception:
                    logger.debug("_cleanup: suppressed exception", exc_info=True)
                self._h_thread = None

            if self._h_process is not None:
                try:
                    kernel32.CloseHandle(wintypes.HANDLE(self._h_process))
                except Exception:
                    logger.debug("_cleanup: suppressed exception", exc_info=True)
                self._h_process = None

            # Delete attribute list if it was initialized
            if self._attr_list_buf is not None:
                try:
                    kernel32.DeleteProcThreadAttributeList(self._attr_list_buf)
                except Exception:
                    logger.debug("_cleanup: suppressed exception", exc_info=True)
                self._attr_list_buf = None

        @property
        def is_running(self) -> bool:
            if not self._running or self._h_process is None:
                return False
            # 检查进程是否还在运行
            code = wintypes.DWORD(0)
            kernel32.GetExitCodeProcess(
                wintypes.HANDLE(self._h_process),
                ctypes.byref(code)
            )
            return code.value == STILL_ACTIVE

else:
    # Unix 系统
    import pty
    import select
    import signal
    import struct
    import fcntl
    import termios

    class UnixBackend(TerminalBackend):
        """Unix 终端后端 - 使用 pty/posix_spawn"""

        def __init__(self):
            super().__init__()
            self._master_fd: Optional[int] = None
            self._child_pid: Optional[int] = None
            self._exec_status_fd: Optional[int] = None
            self._reader_thread: Optional[threading.Thread] = None
            self._cols = 80
            self._rows = 24
            # 串行化 write：PARSE_ON_READER_THREAD 开启后，读取线程会为
            # DSR/DA 等查询回写应答，与 GUI 线程的键入并发写同一 master fd。
            # 单次 os.write 的多段循环若交错会在 PTY 里字节错位。
            self._write_lock = threading.Lock()
            # 唤醒管道：stop() 往里写一个字节，读取线程的 select 立刻返回，
            # 不必等 100ms 轮询周期。stop 走的是 GUI 线程且要 join 读取线程，
            # 关一批终端（退出程序）时这些等待是串行相加的。
            self._wake_r = self._wake_w = None
            # stop() 已发起：读取线程退出时不再为"子进程还没被回收"轮询 1 秒
            # （交互式 shell / 全屏程序普遍忽略 SIGTERM，那 1 秒几乎必等满）
            self._stop_requested = False

        def start(self, command: List[str], cwd: Optional[str] = None,
                  cols: int = 80, rows: int = 24) -> bool:
            if self.begin_start(command, cwd, cols, rows) is None:
                return False
            return self.finish_start()

        def begin_start(self, command, cwd, cols, rows) -> Optional[int]:
            """Spawn a clean interpreter and return the exec-status pipe."""
            if self._child_pid is not None:
                return None

            # A naturally exited shell can already be reaped while its I/O
            # resources still belong to this backend. Never overwrite live fds.
            if self._master_fd is not None:
                self._cleanup()
            self._interrupt_suffix_pending = b''

            self._cols = cols
            self._rows = rows

            try:
                # Allocate per launch: stop and failed launches close both ends.
                self.start_error = ""
                self._stop_requested = False
                env = self._child_environment(cols, rows)
                self._wake_r, self._wake_w = os.pipe()
                self._master_fd, slave_fd = pty.openpty()

                # No Python code executes between fork and exec in the GUI.
                # The helper becomes the shell in place, retaining PID ownership.
                try:
                    self._set_pty_size(slave_fd, cols, rows)
                    self._exec_status_fd, error_write = os.pipe()
                    self._exec_status = bytearray()
                    try:
                        argv = [*self._launcher_command(), cwd or '', *command]
                        actions = [(os.POSIX_SPAWN_DUP2, slave_fd, fd) for fd in (0, 1, 2)]
                        actions.append((os.POSIX_SPAWN_DUP2, error_write, 3))
                        self._child_pid = os.posix_spawn(argv[0], argv, env, file_actions=actions)
                    finally:
                        os.close(error_write)
                finally:
                    os.close(slave_fd)
                return self._exec_status_fd
            except Exception as exc:
                self.start_error = str(exc)
                self._cleanup()
                return None

        @staticmethod
        def _launcher_command():
            if getattr(sys, 'frozen', False):
                return [sys.executable, '--pty-exec']
            # Ignore user startup hooks and PYTHONPATH until the actual exec.
            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pty_launcher.py')
            return [sys.executable, '-I', '-S', script]

        def finish_start(self, *, blocking=True) -> Optional[bool]:
            try:
                os.set_blocking(self._exec_status_fd, blocking)
                while True:
                    try:
                        data = os.read(self._exec_status_fd, 1025)
                    except BlockingIOError:
                        return None  # Qt will notify again on error or close-on-exec.
                    if not data:
                        break
                    self._exec_status.extend(data)
                os.close(self._exec_status_fd)
                self._exec_status_fd = None
                if self._exec_status != b'\0':
                    error = self._exec_status.lstrip(b'\0') or b'PTY launcher exited before exec'
                    raise RuntimeError(error.decode("utf-8", "replace"))
                self._running = True
                self._input_closed = False
                self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
                self._reader_thread.start()
                return True

            except Exception as e:
                self.start_error = str(e)
                logger.error(f"[UnixBackend] Error starting process: {e}")
                self._cleanup()
                return False

        @staticmethod
        def _child_environment(cols, rows):
            """Build the shell environment in the parent, including its notification PID."""
            # 设置环境变量
            env = scrub_packaging_env(os.environ.copy())
            env['TERM'] = 'xterm-256color'
            env['COLORTERM'] = 'truecolor'
            env['COLUMNS'] = str(cols)
            env['LINES'] = str(rows)
            env['TERM_PROGRAM'] = GRAPHICS_TERM_PROGRAM
            env.pop('TERM_PROGRAM_VERSION', None)
            env['FORCE_COLOR'] = '3'  # 强制 24-bit 颜色支持
            # Claude Code 2.x 默认进备用屏幕（1049）+ 内部虚拟滚动 +
            # 鼠标上报："跨页"的历史都在 claude 进程内部，终端侧没有
            # scrollback，拖选到边缘无从滚动 → 无法跨页复制。禁用备用
            # 屏幕让 claude 回到内联渲染，输出进入本终端的 scrollback，
            # 现有的拖选自动滚动/跨页复制即可用。setdefault：用户在外部
            # 或 shell 里显式设置的值优先。
            env.setdefault('CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN', '1')
            # 用单独的变量标识 "运行在 Smart Terminal 里"。
            # 配合 ~/.claude/scripts/claude-stop-notify.sh：用户点击
            # 通知 → 用 SMART_TERMINAL_PID 把对应那个 Smart Terminal
            # 窗口（Python 进程）拉到前台。
            env['SMART_TERMINAL'] = '1'
            env['SMART_TERMINAL_PID'] = str(os.getpid())
            # 清除其他终端的标识，避免冲突的检测
            for stale in ('LC_TERMINAL', 'LC_TERMINAL_VERSION', 'KITTY_WINDOW_ID'):
                env.pop(stale, None)

            # 确保 UTF-8 编码支持（修复中文等 Unicode 字符显示乱码问题）
            if 'LANG' not in env or 'UTF-8' not in env.get('LANG', ''):
                env['LANG'] = 'en_US.UTF-8'
            if 'LC_ALL' not in env:
                env['LC_ALL'] = env['LANG']

            # 清除 macOS Terminal.app 的会话恢复相关环境变量
            # 这些变量会导致 zsh 尝试恢复之前的会话状态，
            # 产生 "Restored session" 消息和控制字符乱码
            session_vars = [
                'TERM_SESSION_ID',           # Terminal.app 会话ID
                'SHELL_SESSION_DID_INIT',    # Shell 会话已初始化标记
                'SHELL_SESSION_FILE',        # Shell 会话文件路径
                'SHELL_SESSION_HISTFILE',    # Shell 会话历史文件
                'SHELL_SESSION_HISTFILE_NEW', # 新会话历史文件
                'SHELL_SESSION_HISTORY',     # Shell 会话历史
                'SHELL_SESSION_DIR',         # Shell 会话目录
                'SECURITYSESSIONID',         # Security 会话ID
                'ITERM_SESSION_ID',          # iTerm2 会话ID（如果有）
                'ITERM_PROFILE',             # iTerm2 配置文件（避免被识别为 iTerm）
            ]
            for var in session_vars:
                env.pop(var, None)

            return env

        def _set_pty_size(self, fd: int, cols: int, rows: int):
            """设置 PTY 大小"""
            size = struct.pack('HHHH', rows, cols, 0, 0)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, size)

        def _read_master_once(self) -> bytes:
            try:
                return os.read(self._master_fd, 65536)
            except OSError as error:
                # Linux PTY 在 slave 关闭后以 EIO 表示 EOF。将其统一为空读，
                # 让攒批逻辑先交付此前已读取的最后一段，再在下一轮收尾。
                if error.errno == errno.EIO:
                    return b''
                raise

        def _master_has_data(self, timeout: float) -> bool:
            r, _, _ = select.select([self._master_fd], [], [], max(0.0, timeout))
            return bool(r)

        def pause_reader(self):
            """Wake the sole PTY reader at a batch boundary, without hanging up."""
            if not self.is_running or self._reader_thread is None:
                raise OSError("Terminal already exited")
            self._handoff = True
            os.write(self._wake_w, b'x')

        def resume_reader(self):
            self._handoff = False
            if self.is_running:
                self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
                self._reader_thread.start()

        def release_master(self, exit_fd):
            # The GUI remains the parent until it exits. Only it can waitpid.
            pid, self._child_pid = self._child_pid, None
            self._running = False
            self.on_output = self.on_exit = None
            self._cleanup()

            def reap():
                try:
                    _, status = os.waitpid(pid, 0)
                    os.write(exit_fd, str(self._decode_wait_status(status)).encode())
                except OSError:
                    # The host can close the status pipe first during shutdown.
                    logger.debug("Could not forward adopted PTY exit status", exc_info=True)
                finally:
                    os.close(exit_fd)
            threading.Thread(target=reap, daemon=True).start()

        def prepare_adoption(self):
            # Allocate before acknowledging the handoff so descriptor
            # exhaustion is recoverable by the original reader.
            self._wake_r, self._wake_w = os.pipe()

        def adopt_master(self, fd, process):
            self._master_fd = fd
            self._adopted = process
            self._child_pid = process.pid
            self._running = True
            self._input_closed = False
            self.resume_reader()

        def _read_loop(self):
            """后台读取循环（攒批逻辑在基类 _pump_reads）"""
            # Output and stop both wake select directly. Only child reaping
            # needs a timeout (a descendant can keep the PTY slave open).
            next_check = time.monotonic() + 1.0
            while self._running:
                try:
                    ready, _, _ = select.select(
                        [self._master_fd, self._wake_r], [], [], max(0.0, next_check - time.monotonic()))
                    if self._wake_r in ready:
                        if getattr(self, '_handoff', False):
                            os.read(self._wake_r, 1)
                            return
                        break       # stop() 叫醒的：不读，直接收尾
                    if ready:
                        try:
                            # 读取合并（按时间窗攒批）在基类 _pump_reads 里，与
                            # Windows 后端共用同一实现
                            if not self._pump_reads(
                                    self._read_master_once,
                                    self._master_has_data,
                                    self._read_master_once):
                                # EOF - 进程已退出
                                break
                        except (BlockingIOError, InterruptedError):
                            continue
                        except OSError:
                            break
                    elif self._child_pid:
                        # Keep the deadline across bursts. Drain readable data
                        # before waitpid so the last output reaches the terminal.
                        next_check = time.monotonic() + 1.0
                        if hasattr(self, '_adopted'):
                            if self._adopted.is_running():
                                continue
                            break
                        try:
                            pid, status = os.waitpid(self._child_pid, os.WNOHANG)
                        except ChildProcessError:
                            self._child_pid = None
                            break
                        if pid != 0:
                            self._child_pid = None
                            self._running = False
                            exit_callback = self.on_exit
                            if exit_callback:
                                exit_callback(self._decode_wait_status(status))
                            return

                except ChildProcessError:
                    break
                except Exception:
                    # 以前静默 break：on_output 回调里逃逸的异常会让读取线程
                    # 悄悄死掉，终端看起来"卡死"却没有任何日志
                    logger.exception("[UnixBackend] reader thread aborted")
                    break

            # Reap the child process to avoid zombies (EOF or error path)
            if hasattr(self, '_adopted'):
                self._running = False
                if self.on_exit:
                    self.on_exit(-1)  # Only the original parent has the exit status.
                return
            self._reap_child(wait=True)

        @staticmethod
        def _decode_wait_status(status: int) -> int:
            """Decode raw os.waitpid status into an exit code."""
            if os.WIFEXITED(status):
                return os.WEXITSTATUS(status)
            elif os.WIFSIGNALED(status):
                return -os.WTERMSIG(status)
            return -1

        def _reap_child(self, wait: bool = False):
            """Reap the child process to prevent zombies.

            wait=True（读取线程 EOF 路径）：PTY 的 EOF 往往比内核完成子进程
            退出早一点点，单次 WNOHANG 可能拿到 0，于是 on_exit 永不触发、
            _running 永远 True。这里有界轮询最多 ~1s；仍未退出也按"会话已
            结束"处理（PTY 已经没了，终端侧无事可做），并记日志。
            """
            if self._child_pid is None:
                return
            # 是 stop() 在收尾：子进程多半还活着（等 master 关闭后的 SIGHUP
            # 才会退），轮询 1 秒毫无意义——GUI 线程正 join 着本线程。
            if self._stop_requested:
                wait = False
            attempts = 50 if wait else 1
            try:
                for i in range(attempts):
                    pid, status = os.waitpid(self._child_pid, os.WNOHANG)
                    if pid != 0:
                        self._child_pid = None
                        self._running = False
                        exit_code = self._decode_wait_status(status)
                        exit_callback = self.on_exit
                        if exit_callback:
                            exit_callback(exit_code)
                        return
                    if i + 1 < attempts:
                        time.sleep(0.02)
            except ChildProcessError:
                self._child_pid = None
                if wait:
                    self._running = False
                return
            if wait and self._running:
                logger.warning("[UnixBackend] PTY closed but child %s not "
                               "reaped after 1s; treating session as ended",
                               self._child_pid)
                self._running = False
                exit_callback = self.on_exit
                if exit_callback:
                    exit_callback(-1)

        def write(self, data: bytes) -> bool:
            with self._write_lock:
                if self._master_fd is None or self._input_closed:
                    return False
                try:
                    return self._queue_input(data, lambda: TerminalWriter.for_fd(self._master_fd))
                except OSError:
                    logger.warning('Could not queue terminal input', exc_info=True)
                    return False

        def resize(self, cols: int, rows: int) -> bool:
            if self._master_fd is None:
                return False
            try:
                self._set_pty_size(self._master_fd, cols, rows)
                self._cols = cols
                self._rows = rows

                # TIOCSWINSZ already notifies the foreground process group.
                # A second SIGWINCH can arrive after Readline has redrawn,
                # or target the parent shell while a foreground job owns it.
                return True
            except Exception as e:
                logger.warning(f"[UnixBackend] Resize error: {e}")
                return False

        def stop(self) -> None:
            self._stop_requested = True
            self._running = False

            # 清理回调引用（打破循环引用）
            self.on_output = None
            self.on_exit = None

            # The session host terminates adopted jobs using psutil identities.
            if hasattr(self, '_adopted'):
                self._child_pid = None
            # 发送终止信号
            if self._child_pid:
                try:
                    # Before exec the child can still inherit our SIGTERM handler.
                    # Cancel that startup before it can launch the requested program.
                    sig = signal.SIGKILL if self._exec_status_fd is not None else signal.SIGTERM
                    os.kill(self._child_pid, sig)
                except ProcessLookupError:  # 子进程已退出
                    pass

            # 叫醒卡在 select 里的读取线程
            try:
                if self._wake_w is not None:
                    os.write(self._wake_w, b'x')
            except OSError:
                pass  # 管道已在上一次 _cleanup 里关掉（重复 stop）

            self._cleanup()

        def _cleanup(self):
            """清理资源"""
            with self._write_lock:
                self._input_closed = True
                if self._input_writer is not None:
                    self._input_writer.close()
                    self._input_writer = None
            # 先等待线程退出（已被唤醒管道叫醒，通常瞬间返回）
            if self._reader_thread is not None:
                # An on_exit callback may itself stop or restart the backend.
                if self._reader_thread is not threading.current_thread():
                    self._reader_thread.join(timeout=2.0)
                self._reader_thread = None

            # 然后关闭文件描述符。关 master 会让内核给 shell 发 SIGHUP——
            # 忽略 SIGTERM 的交互式 shell 靠这个退出
            if self._master_fd is not None:
                try:
                    os.close(self._master_fd)
                except Exception:
                    logger.debug("_cleanup: suppressed exception", exc_info=True)
                self._master_fd = None
            for attr in ('_exec_status_fd', '_wake_r', '_wake_w'):
                fd = getattr(self, attr, None)
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass  # 已关闭的 fd，无需处理
                    setattr(self, attr, None)

            # Reap the child process to prevent zombies. 此刻它多半刚收到
            # SIGHUP 还没退完，一次 WNOHANG 常常拿到 0——交给后台线程有界
            # 地等它，别让调用线程（GUI）在这里睡
            pid, self._child_pid = self._child_pid, None
            if pid is not None:
                try:
                    reaped, _ = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:  # 已被回收
                    reaped = pid
                if reaped == 0:
                    threading.Thread(target=self._reap_later, args=(pid,),
                                     name=f"pty-reap-{pid}", daemon=True).start()

        @staticmethod
        def _reap_later(pid: int, timeout: float = 5.0):
            """后台回收已被 SIGTERM/SIGHUP 的子进程，最多等 timeout 秒。"""
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    if os.waitpid(pid, os.WNOHANG)[0] != 0:
                        return
                except ChildProcessError:
                    return
                time.sleep(0.05)

        @property
        def is_running(self) -> bool:
            return self._running and self._child_pid is not None


def create_backend(*, managed=False) -> TerminalBackend:
    """创建适合当前平台的终端后端"""
    if IS_WINDOWS:
        return WindowsBackend(managed=managed)
    else:
        return UnixBackend()


def create_widget_backend():
    # Windows needs a stable ConPTY owner from the first launch. A private
    # ordinary host follows the window lifetime and has no detached session.
    if IS_WINDOWS:
        from session_host import ManagedBackend
        return ManagedBackend(ordinary=True)
    return create_backend()
