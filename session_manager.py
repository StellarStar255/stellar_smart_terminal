"""
会话管理模块
负责会话的创建、存储、加载和管理
"""
import json
import os
import re
import threading
from weakref import WeakValueDictionary
from collections import deque
from itertools import chain
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional, Dict, Any
from dataclasses import dataclass, field

from app_logging import get_logger
from file_persistence import atomic_writer, _replace_file
from utils import (
    get_sessions_dir,
    generate_session_id,
    extract_file_paths,
    format_timestamp
)

logger = get_logger(__name__)


class SessionEntry:
    """会话条目

    content 内部按有界分块队列存储，读取时 join 并缓存。
    连续输出合并到同一条目时，`+=` 会把整串复制一遍（总代价 O(n²)），
    长会话大输出下会拖死 GUI 线程，故必须走 append_content。
    """

    # 单条目内容上限（字符数），超过后从最旧内容开始滚动截断
    MAX_CONTENT_CHARS = 10 * 1024 * 1024
    TRUNCATION_MARK = '[...内容过长，较早输出已截断...]\n'
    _PART_CHARS = 4096

    __slots__ = ('type', 'timestamp', 'files', '_parts', '_length', '_truncated', '_content_cache')

    def __init__(self, type: str, content: str = '', timestamp: str = '',
                 files: Optional[List[str]] = None):
        self.type = type  # 'input' 或 'output'
        self.timestamp = timestamp
        self.files: List[str] = files if files is not None else []
        self.content = content

    @property
    def content(self) -> str:
        if self._content_cache is None:
            # Cache reads without collapsing the deque: later eviction should
            # copy at most one small head chunk, never the entire session.
            if self._truncated:
                self._content_cache = ''.join(chain((self.TRUNCATION_MARK,), self._parts))
            else:
                self._content_cache = ''.join(self._parts)
        return self._content_cache

    @content.setter
    def content(self, value: str):
        self._parts = deque()
        self._content_cache = None
        self._length = 0
        self._truncated = False
        self.append_content(value)

    @property
    def content_length(self) -> int:
        """当前内容长度（不触发 join）"""
        return self._length

    def append_content(self, text: str):
        """追加内容，超过上限时滚动丢弃最旧的分段"""
        if not text:
            return
        self._content_cache = None
        start = max(0, len(text) - self.MAX_CONTENT_CHARS)
        if len(text) >= self.MAX_CONTENT_CHARS:
            self._truncated |= bool(start or self._length)
            self._parts.clear()
            self._length = 0
        self._parts.extend(text[i:i + self._PART_CHARS]
                           for i in range(start, len(text), self._PART_CHARS))
        self._length += len(text) - start
        excess = self._length - self.MAX_CONTENT_CHARS
        if excess > 0:
            self._truncated = True
            while excess > 0:
                first = self._parts.popleft()
                removed = min(excess, len(first))
                excess -= removed
                self._length -= removed
                if removed < len(first):
                    self._parts.appendleft(first[removed:])

    def to_dict(self) -> dict:
        return {
            'type': self.type,
            'content': self.content,
            'timestamp': self.timestamp,
            'files': list(self.files),
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'SessionEntry':
        # Filter to known fields only for forward compatibility
        known = {'type', 'content', 'timestamp', 'files'}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Session:
    """会话数据"""
    session_id: str
    start_time: str
    command: str
    entries: List[SessionEntry] = field(default_factory=list)
    end_time: Optional[str] = None
    working_directory: str = ""
    # 单调递增的修订号，任何内容变更都会 +1，供 auto_save 跳过无变化的保存
    revision: int = field(default=0, compare=False)
    # 是否发生过总量滚动截断（最旧条目被丢弃）
    truncated: bool = False

    _total_chars: int = field(default=0, init=False, repr=False, compare=False)

    def __post_init__(self):
        self._total_chars = sum(e.content_length for e in self.entries)

    def to_dict(self) -> dict:
        return {
            'session_id': self.session_id,
            'start_time': self.start_time,
            'end_time': self.end_time,
            'command': self.command,
            'working_directory': self.working_directory,
            'truncated': self.truncated,
            'entries': [e.to_dict() for e in self.entries]
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'Session':
        entries = [SessionEntry.from_dict(e) for e in data.get('entries', [])]
        return cls(
            session_id=data.get('session_id', ''),
            start_time=data.get('start_time', ''),
            end_time=data.get('end_time'),
            command=data.get('command', ''),
            working_directory=data.get('working_directory', ''),
            truncated=bool(data.get('truncated', False)),
            entries=entries
        )

    def get_all_files(self) -> List[str]:
        """获取会话中所有引用的文件"""
        files = set()
        for entry in self.entries:
            files.update(entry.files)
        return list(files)


class SessionManager:
    """会话管理器"""

    # 单个会话的内容总量上限（字符数）。没有上限时长会话（跑一整天 Claude）
    # 的内存占用和每 30s 全量重写的 auto_save 开销都随总输出线性增长。
    # 超限后从最旧条目开始整条丢弃（条目内部另有 10MB 滚动截断兜底）。
    MAX_SESSION_CHARS = 50 * 1024 * 1024

    # History is shared across windows. Only publication and deletion need
    # serialization; path extraction, JSON encoding and fsync stay off this lock.
    _publish_lock = threading.RLock()
    _owners = WeakValueDictionary()

    def __init__(self):
        self._discarded = set()
        self._failed = {}
        self.final_saves = {}
        self.sessions_dir = get_sessions_dir()
        self.current_session: Optional[Session] = None
        self._closed = False
        # auto_save 的序列化和磁盘写入放到后台线程，避免长会话时
        # 每 30 秒在 GUI 线程 json.dump 整个会话造成周期性卡顿
        self._save_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix='session-save')
        self._pending_save: Optional[Future] = None
        self._last_saved_sig: Optional[tuple] = None
        # list_sessions 摘要缓存：文件名 -> ((mtime_ns, size), summary)。
        # 会话文件单个可达 10MB，摘要只需 5 个字段；不缓存的话每次打开
        # 历史对话框都要整文件 json.load 一遍所有会话。
        self.unreadable_sessions = ()
        self._summary_cache: Dict[str, tuple] = {}

    @staticmethod
    def _session_signature(session: Session) -> tuple:
        """会话内容签名，用于跳过无变化的自动保存"""
        return (session.session_id, session.revision)

    def create_session(self, command: str = "claude") -> Session:
        """创建新会话"""
        if self._closed:
            raise RuntimeError("Session manager is closed")
        session = Session(
            session_id=generate_session_id(),
            start_time=format_timestamp(),
            command=command,
            working_directory=os.getcwd()
        )
        with self._publish_lock:
            self._owners[self._record_path(session.session_id)] = self
            self.current_session = session
        return session

    # 超过此长度的输入不在录入时提取文件路径（会话结束时统一补）。
    # 回车提交走 GUI 线程同步路径：贴一大段 base64 给 Claude 时，扫描整段
    # 的开销直接变成肉眼可见的卡顿，而这种内容里本来也没有真实路径。
    _INLINE_PATH_SCAN_MAX = 4096

    def add_input(self, content: str) -> SessionEntry:
        """添加输入记录"""
        if not self.current_session:
            raise RuntimeError("No active session")

        # 与 add_output 同策略：大块内容延迟到 end_session 统一提取路径
        if len(content) <= self._INLINE_PATH_SCAN_MAX:
            files = list(extract_file_paths(content))
        else:
            files = []
        entry = SessionEntry(
            type='input',
            content=content,
            timestamp=format_timestamp(),
            files=files
        )
        self.current_session.entries.append(entry)
        self.current_session._total_chars += entry.content_length
        self.current_session.revision += 1
        self._enforce_total_cap()
        return entry

    def _enforce_total_cap(self):
        """会话总量超过 MAX_SESSION_CHARS 时，从最旧条目开始滚动丢弃。

        至少保留最后一个条目（其自身有条目级 10MB 滚动截断兜底）。
        revision 由调用方（add_input/add_output）已递增，这里不重复加。
        """
        session = self.current_session
        if session is None:
            return
        entries = session.entries
        total = session._total_chars
        if total <= self.MAX_SESSION_CHARS:
            return
        drop = 0
        while len(entries) - drop > 1 and total > self.MAX_SESSION_CHARS:
            total -= entries[drop].content_length
            drop += 1
        if drop:
            del entries[:drop]
            session.truncated = True
        session._total_chars = total

    def add_output(self, content: str) -> SessionEntry:
        """添加输出记录 - 合并连续的输出（优化：延迟文件路径提取）"""
        if not self.current_session:
            raise RuntimeError("No active session")

        # 性能优化：输出时不提取文件路径，减少 I/O 操作
        # 文件路径将在会话结束时统一提取

        # 如果上一个条目也是output，合并到一起
        if (self.current_session.entries and
            self.current_session.entries[-1].type == 'output'):
            last_entry = self.current_session.entries[-1]
            before = last_entry.content_length
            last_entry.append_content(content)
            self.current_session._total_chars += last_entry.content_length - before
            self.current_session.revision += 1
            # 性能优化：合并时不更新时间戳，减少函数调用
            self._enforce_total_cap()
            return last_entry

        # 否则创建新条目（不提取文件路径）
        entry = SessionEntry(
            type='output',
            content=content,
            timestamp=format_timestamp(),
            files=[]  # 延迟提取
        )
        self.current_session.entries.append(entry)
        self.current_session._total_chars += entry.content_length
        self.current_session.revision += 1
        self._enforce_total_cap()
        return entry

    def end_session(self) -> Optional[Session]:
        """结束当前会话；路径补提取与落盘在后台线程完成。

        以前在调用线程（GUI）同步对全部条目跑 extract_file_paths（会话上限
        50MB）再 json.dump 整份文件，关掉跑了一整天的 tab 会冻结数秒。
        现在调用线程只做 to_dict 快照（C 级 join），worker 负责：
        补齐未提取的 files（同时写回快照 dict 与活的 entry.files——列表
        赋值是原子的）→ 原子写文件。单 worker executor 保证与在途的
        auto_save 按提交顺序落盘，旧快照不会覆盖新数据。
        需要等落盘完成（测试/退出前）调用 flush()。
        """
        session = self.current_session
        if not session:
            return None

        session.end_time = format_timestamp()
        data = session.to_dict()
        # 输出条目一律延迟提取；输入条目仅超长的那些延迟（见 _INLINE_PATH_SCAN_MAX）
        pending = [(entry, d) for entry, d in zip(session.entries, data['entries'])
                   if not entry.files]
        self._last_saved_sig = self._session_signature(session)
        self._queue_final(data, pending)
        self.current_session = None
        return session

    def _queue_final(self, data, pending, destination=None):
        sid = data['session_id']
        future = self._save_executor.submit(self._finalize_in_background, data, pending, sid, destination)
        self._pending_save = future
        self.final_saves[sid] = (future, destination)
        return future

    def _finalize_in_background(self, data, pending, session_id, destination=None):
        try:
            for entry, d in pending:
                files = list(extract_file_paths(d['content']))
                d['files'] = files
                entry.files = files
            if destination is None:
                self._write_session_data(data, session_id)
            else:
                self._write_session_data(data, session_id, destination)
        except Exception as exc:
            with self._publish_lock:
                if session_id not in self._discarded:
                    self._failed[session_id] = (data, str(exc))
            logger.warning("session finalize failed: %s", exc)
            raise
        with self._publish_lock:
            self._failed.pop(session_id, None)

    def failed_recordings(self):
        with self._publish_lock:
            return {sid: error for sid, (_, error) in self._failed.items()}

    def discard_failed(self, session_id):
        with self._publish_lock:
            self._failed.pop(session_id, None)

    def retry_recording(self, session_id, destination=None):
        with self._publish_lock:
            job = self.final_saves.get(session_id)
            if (self._closed or session_id not in self._failed
                    or (job is not None and not job[0].done())):
                return None
            data, _ = self._failed[session_id]
            return self._queue_final(data, (), destination)

    def _record_path(self, session_id):
        return self.sessions_dir / f"{session_id}.json"

    def recording_owner(self, session_id):
        with self._publish_lock:
            manager = self._owners.get(self._record_path(session_id))
            active = manager.current_session if manager else None
            return manager if active and active.session_id == session_id else None

    def was_discarded(self, session_id):
        with self._publish_lock:
            return session_id in self._discarded

    def shutdown(self, *, wait=False):
        """Queue the final snapshot and retire the executor without freezing GUI."""
        if not self._closed:
            try:
                self.end_session()
            finally:
                self._closed = True
                self._save_executor.shutdown(wait=wait)
        elif wait:
            self._save_executor.shutdown(wait=True)
        if wait:
            self.flush()
        return self._pending_save

    def flush(self, timeout: float = 30.0):
        """等待后台保存完成；超时/写入失败向调用方报告，不伪装成功。"""
        self._wait_pending_save(timeout)

    _SESSION_ID_RE = re.compile(r'^[\w\-]+$')

    def _validate_session_id(self, session_id: str) -> bool:
        """Validate session_id to prevent path traversal."""
        return bool(self._SESSION_ID_RE.match(session_id))

    def save_session(self, session: Session) -> Path:
        """同步保存会话到文件（原子写入防止损坏）"""
        # 同步保存也排入同一队列，不能绕过尚未完成的旧快照。
        data = session.to_dict()
        future = self._save_executor.submit(
            self._write_session_data, data, session.session_id)
        self._pending_save = future
        path = self._wait_pending_save()
        self._last_saved_sig = self._session_signature(session)
        return path

    def _wait_pending_save(self, timeout: float = 10.0):
        future = self._pending_save
        if future is not None:
            try:
                return future.result(timeout=timeout)
            finally:
                # 超时不是完成，保留引用让后续 flush 仍能追踪任务。
                if future.done() and self._pending_save is future:
                    self._pending_save = None

    def _write_session_data(self, data: dict, session_id: str, destination=None) -> Path:
        file_path = Path(destination) if destination is not None else self._record_path(session_id)

        def publish(source, target):
            with self._publish_lock:
                if session_id not in self._discarded:
                    _replace_file(source, target)

        with atomic_writer(file_path, prefix='.session_', publish=publish) as stream:
            json.dump(data, stream, ensure_ascii=False, separators=(',', ':'))
        return file_path

    def _read_record(self, path):
        """Validate each file independently before exposing it to the UI."""
        try:
            with path.open(encoding="utf-8") as stream:
                data = json.load(stream)
            if (not isinstance(data, dict) or data.get("session_id") != path.stem
                    or not self._validate_session_id(path.stem)
                    or not all(isinstance(data.get(k), str) for k in ("command", "start_time"))
                    or not isinstance(data.get("working_directory", ""), str)
                    or not isinstance(data.get("end_time") or "", str)
                    or not isinstance(data.get("entries", []), list)):
                return None
            for entry in data.get("entries", []):
                if (not isinstance(entry, dict) or not isinstance(entry.get("type"), str)
                        or not isinstance(entry.get("content", ""), str)
                        or not isinstance(entry.get("timestamp", ""), str)
                        or not isinstance(entry.get("files", []), list)
                        or not all(isinstance(f, str) for f in entry.get("files", []))):
                    return None
            return data
        except (OSError, ValueError, RecursionError):
            return None

    def load_session(self, session_id: str) -> Optional[Session]:
        if not self._validate_session_id(session_id):
            return None
        data = self._read_record(self.sessions_dir / f"{session_id}.json")
        return Session.from_dict(data) if data else None

    def list_sessions(self) -> List[Dict[str, Any]]:
        """列出所有会话（摘要信息）；按 (mtime, size) 缓存，未变的文件不重新解析"""
        sessions = []
        unreadable = []
        seen = set()
        for file_path in sorted(self.sessions_dir.glob("*.json"), reverse=True):
            name = file_path.name
            try:
                st = file_path.stat()
            except OSError:
                unreadable.append(name)
                continue
            seen.add(name)
            stamp = (st.st_mtime_ns, st.st_size)
            cached = self._summary_cache.get(name)
            if cached is not None and cached[0] == stamp:
                sessions.append(dict(cached[1]))
                continue
            data = self._read_record(file_path)
            if data is None:
                unreadable.append(name)
                continue
            summary = {
                'session_id': data['session_id'],
                'start_time': data['start_time'],
                'end_time': data.get('end_time', 'N/A'),
                'command': data['command'],
                'working_directory': data.get('working_directory', ''),
                'entry_count': len(data.get('entries', []))
            }
            self._summary_cache[name] = (stamp, summary)
            sessions.append(dict(summary))
        # 文件已删除的缓存条目一并清掉
        for name in list(self._summary_cache):
            if name not in seen:
                self._summary_cache.pop(name, None)
        self.unreadable_sessions = tuple(unreadable)
        return sessions

    @staticmethod
    def matches_filters(record, filters):
        return all(value.casefold() in record.get(key, "").casefold()
                   for key, value in (filters or {}).items())

    def search_sessions(self, query: str, max_results: int = 200,
                        per_session_limit: int = 3,
                        cancel_check=None, filters=None) -> List[Dict[str, Any]]:
        """在全部历史会话的输入/输出里搜关键词（大小写不敏感子串）。

        - 匹配在 strip_ansi 之后的文本上进行：终端原始输出里的颜色转义会把
          关键词切碎（如 "cd \\x1b[32mx"），按原始串搜会漏；
        - 每个会话最多贡献 per_session_limit 条命中（避免一个 10MB 会话刷屏），
          总量 max_results 封顶；按文件名倒序 = 新会话优先；
        - cancel_check() 返回 True 时提前返回已得结果（后台线程可取消）。

        返回 [{'session_id','command','start_time','entry_type','snippet'}...]
        """
        from utils import strip_ansi
        q = (query or '').strip()
        if not q:
            return []
        pattern = re.compile(re.escape(q), re.I)
        results: List[Dict[str, Any]] = []
        for file_path in sorted(self.sessions_dir.glob("*.json"), reverse=True):
            if len(results) >= max_results:
                break
            if cancel_check is not None and cancel_check():
                break
            data = self._read_record(file_path)
            if data is None or not self.matches_filters(data, filters):
                continue
            sid = data.get('session_id', '')
            command = data.get('command', '')
            start_time = data.get('start_time', '')
            hits = 0
            for index, entry in enumerate(data.get('entries', [])):
                if cancel_check and cancel_check():
                    return results
                if hits >= per_session_limit or len(results) >= max_results:
                    break
                raw = entry.get('content', '') or ''
                if not raw:
                    continue
                text = strip_ansi(raw)
                for match in pattern.finditer(text):
                    i = match.start()
                    start = max(0, i - 40)
                    snippet = text[start:match.end() + 60]
                    # Preserve repeated spaces and character indices in the preview.
                    snippet = snippet.replace("\r", " ").replace("\n", " ")
                    results.append({
                        'session_id': sid, 'command': command, 'start_time': start_time,
                        'entry_type': entry['type'], 'snippet': snippet,
                        'snippet_offset': i - start, 'match_length': len(match.group()),
                        'entry_index': index, 'offset': i,
                    })
                    hits += 1
                    if hits >= per_session_limit or len(results) >= max_results:
                        break
        return results

    def delete_session(self, session_id: str, *, stop_active=False) -> bool:
        """Invalidate queued writes only after the on-disk deletion succeeds."""
        if not self._validate_session_id(session_id):
            return False
        path = self._record_path(session_id)
        with self._publish_lock:
            owner = self._owners.get(path)
            active = self.recording_owner(session_id)
            if active and not stop_active:
                return False
            try:
                path.unlink()
            except FileNotFoundError:
                if not active and not (owner and session_id in owner._failed):
                    return False
            if owner:
                owner._discarded.add(session_id)
                owner._failed.pop(session_id, None)
                if active:
                    owner.current_session = None
            self._summary_cache.pop(path.name, None)
            return True

    def auto_save(self):
        """自动保存当前会话（不结束）

        序列化与写盘在后台线程执行；内容无变化或上一次写入未完成时跳过。
        """
        session = self.current_session
        if self._closed or not session:
            return
        if self._pending_save is not None and not self._pending_save.done():
            return
        sig = self._session_signature(session)
        if sig == self._last_saved_sig:
            return
        # 快照必须在调用线程完成：to_dict 会读取 entries，
        # 后台线程只拿纯 dict/str，不再触碰会话对象
        data = session.to_dict()
        self._last_saved_sig = sig
        self._pending_save = self._save_executor.submit(
            self._save_in_background, data, session.session_id, sig)

    def _save_in_background(self, data: dict, session_id: str, sig: tuple):
        try:
            self._write_session_data(data, session_id)
        except Exception as e:
            logger.warning(f"session auto_save failed: {e}")
            # 写失败则撤销签名，让下一轮 auto_save 重试
            if self._last_saved_sig == sig:
                self._last_saved_sig = None
            raise
