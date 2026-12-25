"""
工具函数模块
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import List, Set
from app_logging import get_logger
from file_persistence import atomic_writer
logger = get_logger(__name__)

# 支持的文件扩展名
IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.svg', '.ico'}
DOCUMENT_EXTENSIONS = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.txt', '.csv'}
CODE_EXTENSIONS = {'.py', '.js', '.ts', '.jsx', '.tsx', '.html', '.css', '.json', '.yaml', '.yml', '.md'}

ALL_EXTENSIONS = IMAGE_EXTENSIONS | DOCUMENT_EXTENSIONS | CODE_EXTENSIONS


def utf16_length(text: str) -> int:
    """Length in the code units used by Qt text cursors and selections."""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


_URL_PREFIX = re.compile(r'https?://|www\.')
_URL_DELIMITERS = frozenset('<>"{}|\\^`[]，。！？、；：【】《》「」『』“”‘’…')


def plain_url_spans(text: str):
    """Only infer boundaries for plain text. Explicit links supply their own targets."""
    cursor = 0
    while match := _URL_PREFIX.search(text, cursor):
        start = match.start()
        end = match.end()
        closing = []
        while end < len(text):
            ch = text[end]
            if ch.isspace() or ch in _URL_DELIMITERS:
                break
            if ch in '(（':
                closing.append(')' if ch == '(' else '）')
            elif ch in ')）':
                if not closing or closing.pop() != ch:
                    break
            end += 1
        url = text[start:end].rstrip(".,;:!?'")
        if len(url) > len(match.group()):
            yield start, start + len(url), 'https://' + url if url.startswith('www.') else url
        cursor = end


def plain_url_at(text: str, offset: int) -> str:
    for start, end, url in plain_url_spans(text):
        if start > offset:
            break
        if offset < end:
            return url
    return ""


def parse_search_tokens(query: str) -> list:
    """把搜索框文本拆成空格分隔的关键词（小写、去空白、去重保序）。

    多个关键词是 AND 关系：例如 "stellar terminal" 拆成 ['stellar', 'terminal']，
    可命中 "stellar_smart_terminal"。返回空列表表示「不过滤」。
    """
    seen = set()
    tokens = []
    for tok in query.lower().split():
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def name_matches_tokens(name: str, tokens: list) -> bool:
    """文件名是否命中全部关键词（大小写不敏感的子串 AND 匹配）。"""
    if not tokens:
        return True
    low = name.lower()
    return all(tok in low for tok in tokens)

# 文件路径提取：锚点 + 片段扫描，**不使用可回溯的路径体正则**。
#
# 历史教训：早先写成 `(/[^\s:*?"<>|\r\n]+\.(?:ext))` 这类「路径体 + 扩展名」的
# 正则，路径体能吃掉分隔符，于是每个候选起点都要把后面整段文本回溯一遍。
# 终端里贴一段 base64（超长、无空格）就是最坏输入：160KB 实测 585ms，而且
# 一个路径都匹配不到。把字符类改成不含 '/' 只是把复杂度从「字符数的平方」
# 降到「斜杠数的平方」——本机看着好了，CI 上 160KB 仍是 40KB 的 9 倍。
#
# 现在的做法全程线性、无回溯：
#   1. 按「停止符」把文本切成最长片段（路径不可能跨越空白/引号等）——一次扫描；
#   2. 只在扩展名锚点处展开：锚点正则本身没有可回溯的量词；
#   3. 每个锚点向左取到所在片段起点（O(1)，片段边界已知），再按 Unix/
#      Windows/相对三种形态裁剪，全是字符串切片。
# 语义与旧正则逐条对齐，见 tests/test_utils.py 与 tests/test_extract_paths_perf.py。

# 扩展名按长度降序：正则的 | 是最左优先而非最长优先，'js' 排在 'json' 前面
# 会把 report.json 截成 report.js。后随 (?![\w.]) 确保扩展名是整体结尾。
_ext_pattern = '|'.join(
    ext[1:] for ext in sorted(ALL_EXTENSIONS, key=len, reverse=True))
_RE_EXT_ANCHOR = re.compile(
    r'\.(?:' + _ext_pattern + r')(?![\w.])', re.IGNORECASE)
# 路径体不可能包含这些字符（':' 单列：Windows 盘符要靠它定位）
_RE_PATH_RUN = re.compile(r'[^\s:*?"<>|]+')
# 相对路径体允许的字符（与旧 _RE_REL_PATH 的字符类一致）
_REL_CHARS = set(
    'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-./\\')
# 相对路径必须紧跟在行首/空白/左括号之后（与旧正则的 (?:^|[\s(]) 一致）
_REL_BOUNDARY = set(' \t\r\n\f\v(')
# 单条路径的长度上限：向左展开最多回溯这么多字符，保证每个锚点的处理是 O(1)
_MAX_PATH_LEN = 2048


def get_project_root() -> Path:
    """获取项目根目录"""
    return Path(__file__).parent


def is_frozen() -> bool:
    """是否运行在 PyInstaller 等打包产物中"""
    return bool(getattr(sys, 'frozen', False))


def get_data_dir() -> Path:
    """用户数据目录（配置 / 会话 / 导出等的统一根目录）。

    - 环境变量 STELLAR_DATA_DIR 优先：显式指定数据目录（测试隔离用——
      测试会实例化 MainWindow 并在关闭时保存配置，没有隔离就会写真实
      配置文件；也可用于便携安装）。
    - 源码运行：返回项目目录（Path(__file__).parent），与历史行为完全一致，
      现有用户数据仍在原位被找到。
    - 打包运行（frozen）：返回并创建平台标准的用户数据目录，避免把数据写进
      .app bundle 内部（/Applications 下无写权限，且 App Translocation 会
      让 bundle 路径每次启动都变化）。
    """
    override = os.environ.get('STELLAR_DATA_DIR')
    if override:
        data_dir = Path(override)
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir
    if not is_frozen():
        return Path(__file__).parent
    if sys.platform == 'darwin':
        data_dir = Path.home() / "Library" / "Application Support" / "StellarSmartTerminal"
    elif sys.platform == 'win32':
        appdata = os.environ.get('APPDATA')
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        data_dir = base / "StellarSmartTerminal"
    else:
        data_dir = Path.home() / ".local" / "share" / "StellarSmartTerminal"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_config_path() -> Path:
    """主配置文件路径（.smart_terminal_config.json）"""
    return get_data_dir() / ".smart_terminal_config.json"


def get_sessions_dir() -> Path:
    """获取会话存储目录"""
    sessions_dir = get_data_dir() / "sessions"
    sessions_dir.mkdir(exist_ok=True)
    return sessions_dir


def get_exports_dir() -> Path:
    """获取导出目录"""
    exports_dir = get_data_dir() / "exports"
    exports_dir.mkdir(exist_ok=True)
    return exports_dir


_last_session_id = None


def generate_session_id() -> str:
    """生成会话ID（含微秒，并保证单进程内严格递增唯一）。

    Windows 的时钟粒度约 1ms+，连续两次调用可能拿到完全相同的时间戳
    （CI 实测碰撞）；ID 是定宽零填充格式，字符串比较即时间序，碰撞时把
    上一个 ID 的微秒段 +1。微秒段用尽（同一刻 100 万次调用）时等下一个时钟刻。
    """
    global _last_session_id
    sid = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    while _last_session_id is not None and sid <= _last_session_id:
        head, us = _last_session_id.rsplit("_", 1)
        if int(us) < 999999:
            sid = f"{head}_{int(us) + 1:06d}"
        else:
            sid = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    _last_session_id = sid
    return sid


def _scan_path_candidates(text: str) -> Set[str]:
    """线性扫描出路径候选（不验证存在性）。实现说明见 _RE_EXT_ANCHOR 处的注释。

    对每个扩展名锚点，向左取到所在片段的起点，再按三种形态裁剪：
      · Unix 绝对：片段内第一个 '/' 起（'/' 与扩展名之间至少要有一个字符）；
      · Windows 绝对：片段前紧邻 "<字母>:" 且片段以 / 或 \\ 开头；
      · 相对：片段尾部由 [\\w\\-./\\\\] 组成的最长部分，且其前边界是
        行首/空白/左括号。
    三者可同时命中同一锚点（与旧正则并集的行为一致）。
    """
    out = set()
    # Every supported filename has an extension. Avoid tokenizing large pasted
    # payloads (such as base64 images) when no extension is possible.
    if not text or '.' not in text:
        return out

    runs = list(_RE_PATH_RUN.finditer(text))
    if not runs:
        return out

    run_idx = 0
    n_runs = len(runs)
    for anchor in _RE_EXT_ANCHOR.finditer(text):
        dot = anchor.start()
        end = anchor.end()
        # 锚点所在的片段（两者都按位置递增，指针只前进不回退 → 整体线性）
        while run_idx < n_runs and runs[run_idx].end() <= dot:
            run_idx += 1
        if run_idx >= n_runs:
            break
        run = runs[run_idx]
        if run.start() > dot:
            continue  # 锚点落在停止符上（理论上不会发生）
        start = max(run.start(), dot - _MAX_PATH_LEN)

        # --- Unix 绝对路径 ---
        slash = text.find('/', start, dot)
        if slash != -1 and slash + 1 < dot:
            out.add(text[slash:end])

        # --- Windows 绝对路径（片段前面是 "C:"，片段以分隔符开头）---
        if (start >= 2 and text[start - 1] == ':' and text[start - 2].isalpha()
                and text[start] in '\\/'):
            out.add(text[start - 2:end])

        # --- 相对路径 ---
        j = dot
        while j > start and text[j - 1] in _REL_CHARS:
            j -= 1
        if j < dot and (j == 0 or text[j - 1] in _REL_BOUNDARY):
            out.add(text[j:end])

    return out


def extract_file_paths(text: str, validate_exists: bool = True) -> Set[str]:
    """从文本中提取文件路径

    Args:
        text: 要搜索的文本
        validate_exists: 是否验证文件存在（默认True，设为False可提高性能）

    Returns:
        匹配到的文件路径集合
    """
    paths = _scan_path_candidates(text)

    # 如果不需要验证存在性，直接返回
    if not validate_exists:
        return paths

    # 过滤存在的文件
    valid_paths = set()
    cwd = Path.cwd()
    for p in paths:
        path = Path(p)
        try:
            if path.exists() and path.is_file():
                valid_paths.add(str(path.absolute()))
            elif not path.is_absolute():
                # 尝试在当前目录查找
                cwd_path = cwd / p
                if cwd_path.exists() and cwd_path.is_file():
                    valid_paths.add(str(cwd_path.absolute()))
        except (OSError, ValueError):
            # 忽略无效路径
            continue

    return valid_paths


def copy_files_to_export(files: List[str], export_dir: Path) -> dict:
    """
    复制文件到导出目录
    返回原路径到新路径的映射
    """
    assets_dir = export_dir / "assets"
    assets_dir.mkdir(exist_ok=True)

    mapping = {}
    for file_path in files:
        src = Path(file_path)
        if src.exists():
            # 避免文件名冲突
            dest_name = src.name
            dest = assets_dir / dest_name
            counter = 1
            while dest.exists():
                stem = src.stem
                suffix = src.suffix
                dest_name = f"{stem}_{counter}{suffix}"
                dest = assets_dir / dest_name
                counter += 1

            shutil.copy2(src, dest)
            mapping[file_path] = str(dest.relative_to(export_dir))

    return mapping


_RE_ANSI_STRIP = re.compile('|'.join([
    r'\x1b\[[0-9;?]*[a-zA-Z]',          # CSI序列 (包括 \x1b[?25h 等)
    r'\x1b\](?:[^\x07\x1b]|\x1b[^\\])*(?:\x07|\x1b\\)',  # OSC序列 (BEL 或 ST 终止)
    r'\x1b[PX^_].*?\x1b\\',             # 其他转义序列
    r'\x1b[()][AB012]',                  # 字符集选择
    r'\x1b[=>]',                         # 键盘模式
    r'\x1b\[[\d;]*[ q]',                # 光标样式
    r'\r',                               # 回车符（避免覆盖行）
]))
_RE_CONTROL_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def strip_ansi(text: str) -> str:
    """移除ANSI转义序列和终端控制字符"""
    result = _RE_ANSI_STRIP.sub('', text)
    result = _RE_CONTROL_CHARS.sub('', result)
    return result


def is_image_file(path: str) -> bool:
    """判断是否为图片文件"""
    return Path(path).suffix.lower() in IMAGE_EXTENSIONS


def format_timestamp(dt: datetime = None) -> str:
    """格式化时间戳"""
    if dt is None:
        dt = datetime.now()
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def format_file_size(size_bytes: int) -> str:
    """格式化文件大小"""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    for unit in ['KB', 'MB', 'GB']:
        size_bytes /= 1024
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
    return f"{size_bytes / 1024:.1f} TB"


def read_config_json(file_path: Path):
    """读取共享 JSON 配置：返回 (data_dict, ok)。

    - 文件不存在：返回 ({}, True)（视为新装环境，调用方可放心写入）。
    - 文件存在但解析失败 / 读取出错：返回 ({}, False)。
      调用方拿到 ok=False 时应当 **放弃本次保存**，避免把别的进程刚写到一半的
      配置当作"已损坏"全部丢弃 —— 这正是多窗口下 git_proxy / presets 莫名
      被清空的根因。
    """
    try:
        if not file_path.exists():
            return {}, True
        with open(file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if data is None:  # legacy empty configuration
            return {}, True
        if not isinstance(data, dict):
            return {}, False
        return data, True
    except (OSError, json.JSONDecodeError, ValueError):
        return {}, False


def atomic_write_json(file_path: Path, data) -> bool:
    """原子保存 UTF-8 JSON；失败返回 False，保持旧配置与其权限不变。

    成功后新文件仅属主可读写（mkstemp 的 0600），保护配置中的密钥。
    跨进程读改写锁由 app_config 管理。
    """
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        with atomic_writer(file_path, prefix='.config_') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        return True
    except OSError:
        logger.warning('Could not save config %s', file_path, exc_info=True)
        return False


# ===== 完成提示音（绿点点亮时播放，可在设置里选） =====
# macOS 走系统自带音效（/System/Library/Sounds/*.aiff），用 afplay 播放最稳；
# 其它平台暂不枚举系统音，list_notify_sounds 返回空 → 设置里只有「无」。

_MAC_SOUND_DIRS = (
    Path("/System/Library/Sounds"),
    Path.home() / "Library" / "Sounds",
)


def list_notify_sounds() -> List[str]:
    """返回可选的提示音名称列表（不含扩展名，按字母序）。

    仅在 macOS 上枚举系统/用户音效目录里的 .aiff；其它平台返回空列表。
    """
    if sys.platform != "darwin":
        return []
    names = set()
    for d in _MAC_SOUND_DIRS:
        try:
            for f in d.glob("*.aiff"):
                names.add(f.stem)
        except OSError:  # 尽力而为，失败不影响主流程
            pass
    return sorted(names)


def _resolve_notify_sound_path(name: str):
    for d in _MAC_SOUND_DIRS:
        p = d / f"{name}.aiff"
        if p.exists():
            return p
    return None


def play_notify_sound(name: str) -> None:
    """异步播放指定提示音；name 为空或找不到文件时静默返回。

    非阻塞：用 Popen 启动 afplay 后立即返回，绝不卡 GUI 线程。
    """
    if not name or sys.platform != "darwin":
        return
    path = _resolve_notify_sound_path(name)
    if path is None:
        return
    try:
        subprocess.Popen(
            ["/usr/bin/afplay", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        logger.debug("play_notify_sound: afplay failed", exc_info=True)


# ---------- 全局勾选框对勾图标 ----------

# 白色对勾，viewBox 16：QSS 的 image: 不缩放位图，SVG 在任意 DPR 下都清晰
_CHECKMARK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
    '<path d="M3.5 8.5l3 3 6-7" fill="none" stroke="#ffffff" '
    'stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>'
)
_checkmark_url_cache = None


def checkbox_checkmark_url() -> str:
    """勾选框白色对勾 SVG 的路径（供 QSS `image: url(...)` 引用）。

    QSS 的 image 只认文件路径，故惰性写入临时目录一次并缓存。
    返回正斜杠路径（Windows 的 QSS url 同样要求 /）；写盘失败返回 ''，
    调用方应跳过 image 规则（回退为无对勾的实心块，不影响功能）。
    """
    global _checkmark_url_cache
    if _checkmark_url_cache is None:
        d = Path(tempfile.gettempdir()) / 'smart_terminal_assets'
        p = d / 'checkmark.svg'
        try:
            d.mkdir(exist_ok=True)
            p.write_text(_CHECKMARK_SVG, encoding='utf-8')
        except OSError:
            return ''
        _checkmark_url_cache = str(p).replace('\\', '/')
    return _checkmark_url_cache

def app_icon_path() -> Path:
    """运行时 app 图标的源图路径（窗口图标 / Dock / 主题 Tint 上色共用）。

    macOS 必须用带透明留白的 Dock 母版（scripts/make_mac_icon.py 生成）：
    QApplication.setWindowIcon 会接管 Dock 图标——连打包版 Info.plist 的
    icns 都会被运行时设置盖掉，满幅图会显得比其他 app 大一圈、圆角偏方。
    Windows 任务栏 / Linux dock 的规范就是满幅，仍用原图。
    """
    base = Path(__file__).resolve().parent / 'assets'
    if sys.platform == 'darwin':
        padded = base / 'smart_terminal_icon_mac.png'
        if padded.exists():
            return padded
    return base / 'smart_terminal.png'


def rect_visible_on_any_screen(x: int, y: int, w: int, h: int,
                               min_overlap: int = 40) -> bool:
    """保存的窗口几何 (x, y, w, h) 在当前任一显示器上是否露出足够抓得到的一块。

    恢复几何前的可见性判断以前只看 primaryScreen：左侧副屏（x 为负）、右侧
    副屏（x 大于主屏宽）上的窗口每次启动都被拉回主屏。这里改成对
    QApplication.screens() 逐块比对 availableGeometry，露出的交集至少
    min_overlap × min_overlap 像素才算可见——只剩一条窄边在屏幕里的窗口
    用户根本抓不到，按不可见处理让调用方退回默认位置。
    拿不到任何屏幕（极早期 / 无头环境）时返回 False，调用方走默认几何。
    """
    try:
        from PyQt6.QtCore import QRect
        from PyQt6.QtWidgets import QApplication
        screens = QApplication.screens()
    except Exception:
        return False
    rect = QRect(int(x), int(y), max(1, int(w)), max(1, int(h)))
    for screen in screens or []:
        try:
            avail = screen.availableGeometry()
        except Exception:
            continue
        overlap = rect.intersected(avail)
        if overlap.width() >= min_overlap and overlap.height() >= min_overlap:
            return True
    return False
