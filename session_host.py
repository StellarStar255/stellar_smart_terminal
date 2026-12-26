"""One opt-in PTY owner per live session. Local authenticated IPC, no pickle."""
import codecs
import json
import os
from pathlib import Path
from multiprocessing.connection import Client, Listener, answer_challenge, deliver_challenge
from multiprocessing import AuthenticationError
import queue
import re
import secrets
import signal
import shutil
import subprocess
import sys
import threading
import time

PROTOCOL = 1
DEFAULT_TTL = 8 * 3600
IDLE_TIMEOUT = 3600
LIMIT = 8 * 1024 * 1024
WINDOWS = os.name == 'nt'
ERRORS = (OSError, EOFError, AuthenticationError, ValueError)


def directory():
    default = (Path(os.environ['STELLAR_DATA_DIR']) / 'live-terminals'
               if os.environ.get('STELLAR_DATA_DIR') else Path.home() / '.stellar-terminal' / 'sessions')
    return Path(os.environ.get('STELLAR_SESSION_HOME', default)).absolute()


def private_dir():
    path = directory()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or (not WINDOWS and (path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077)):
        raise PermissionError(str(path))
    return path


def credential(sid):
    if not re.fullmatch('[a-f0-9]{32}', sid):
        raise ValueError('Invalid session id')
    return private_dir() / (sid + '.key')


def reserve_session(file, *, ordinary=False, promote=False):
    import app_config
    from PyQt6.QtCore import QLockFile
    lock = QLockFile(str(file.parent / 'reserve.lock'))
    if not lock.tryLock(0 if promote else 3000):
        raise OSError('Session registry busy')
    try:
        limit = session_limit(app_config.read_config())
        if not ordinary and limit and sum(
                not retire_dead_host(p) and not p.with_suffix('.ordinary').exists()
                for p in file.parent.glob('*.key')) >= limit:
            raise OSError(f'Managed terminal limit reached ({limit})')
        if promote:
            file.with_suffix('.ordinary').unlink()
            return
        stream = file.open('xb')
        try:
            with stream:
                stream.write(secrets.token_bytes(32))
            if ordinary:
                file.with_suffix('.ordinary').touch()
        except OSError:
            file.unlink(missing_ok=True)
            raise
    finally:
        lock.unlock()


def session_limit(config):
    limit = config.get('session_limit')
    return limit if type(limit) is int and 0 < limit <= 999 else 0


def address(sid):
    if WINDOWS:
        return r'\\.\pipe\stellar-' + sid
    return '/tmp/stellar-' + str(os.getuid()) + '-' + sid + '.sock'


def send(c, obj):
    c.send_bytes(json.dumps(obj, ensure_ascii=False).encode())


def receive(c):
    return json.loads(c.recv_bytes(64 * 1024 * 1024))


class Handshake:
    # Keep the standard multiprocessing mutual authentication protocol, but
    # bound each wait. One interrupted client must not take down the listener.
    def __init__(self, connection):
        self.connection = connection

    def send_bytes(self, data):
        self.connection.send_bytes(data)

    def recv_bytes(self, *args):
        if not self.connection.poll(3):
            raise TimeoutError('Terminal host handshake timed out')
        return self.connection.recv_bytes(*args)


def authenticate(c, key, *, server):
    io = Handshake(c)
    try:
        if server:
            deliver_challenge(io, key)
            answer_challenge(io, key)
        else:
            answer_challenge(io, key)
            deliver_challenge(io, key)
    except Exception:
        c.close()
        raise
    return c


def connect(sid):
    key = credential(sid).read_bytes()
    if len(key) != 32:
        raise ValueError('Invalid session credential')
    return authenticate(Client(address(sid)), key, server=False)


def request(sid, op, **args):
    with connect(sid) as c:
        send(c, dict(op=op, **args))
        if not c.poll(3):
            raise TimeoutError('Host did not respond')
        reply = receive(c)
        if 'error' in reply:
            raise OSError(reply['error'])
        return reply


def retire_dead_host(file):
    # A crashed host cannot remove its credential. Never signal a recorded PID.
    import psutil
    record = file.with_suffix('.owner')
    try:
        if record.exists():
            pid, stamp = json.loads(record.read_text())
            try:
                if psutil.Process(pid).create_time() == stamp:
                    return False
            except psutil.NoSuchProcess:
                pass
        elif time.time() - file.stat().st_mtime < 60:
            return False
        if not re.fullmatch('[a-f0-9]{32}', file.stem):
            return False
        file.unlink(missing_ok=True)
        record.unlink(missing_ok=True)
        marker = file.with_suffix('.ordinary')
        if marker.exists():
            marker.unlink(missing_ok=True)
        else:
            record_exit(file, "lost")
        return True
    except (OSError, ValueError, TypeError, psutil.Error):
        return False


def save_local(sid, suffix, data):
    """Atomic private sidecar. Screen capture requires an explicit per-detach opt-in."""
    import tempfile
    path = credential(sid).with_suffix(suffix)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f'.pending-{sid}-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


RECORD_LIFETIME = 24 * 3600
SCREEN_OUTCOMES = ('failed', 'lost', 'unverified')


def discard_checkpoint(path):
    # A locked file (e.g. on Windows) may outlive its host. Suppress previews
    # across a crash and retry on the next scan, even if the exit was abnormal.
    marker = path.with_suffix('.discard')
    try:
        path.unlink(missing_ok=True)
    except OSError:
        try:
            marker.touch(exist_ok=False)
        except OSError:
            pass
        raise
    marker.unlink(missing_ok=True)


def screen_available(path):
    # Discovery of a lost host can occur days after its last checkpoint.
    try:
        if path.is_symlink() or not path.is_file() or path.with_suffix('.discard').exists():
            return False
        expiry = path.stat().st_mtime + RECORD_LIFETIME
        record = path.with_suffix('.exit')
        if record.exists():
            if (record.is_symlink() or record.stat().st_size >= 32
                    or record.read_text() not in SCREEN_OUTCOMES):
                return False
            expiry = min(expiry, record.stat().st_mtime + RECORD_LIFETIME)
        if time.time() < expiry:
            return True
        if not path.with_suffix('.key').exists():
            path.unlink(missing_ok=True)
    except (OSError, UnicodeError):
        pass
    return False


def read_local(sid, suffix):
    path = credential(sid).with_suffix(suffix)
    if suffix == '.screen' and not screen_available(path):
        raise ValueError('Screen unavailable')
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1048576:
        raise ValueError('No local record')
    return json.loads(path.read_text(encoding='utf-8'))


def check_remaining(sid):
    """Never signal a PID from a record. Match both PID and creation time."""
    import psutil
    record = read_local(sid, '.check')
    remaining = []
    unknown = not record['complete']
    for pid, stamp in record['tasks']:
        try:
            process = psutil.Process(pid)
            if process.create_time() == stamp and not _zombie(process):
                remaining.append((pid, process.name()))
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            unknown = True
    return remaining, unknown


def record_exit(file, reason, *, notify=False):
    # Exit records themselves contain only a reason.
    if reason not in SCREEN_OUTCOMES:
        try:
            discard_checkpoint(file.with_suffix('.screen'))
        except OSError:
            pass
    try:
        with file.with_suffix('.exit').open('x') as stream:
            stream.write(reason)
        if notify and reason in ('completed', 'failed', 'lost', 'unverified'):
            file.with_suffix('.notice').touch()
    except OSError:
        pass


def recent_exits():
    for path in directory().glob('*'):
        # A killed writer never runs save_local's finally block. Only remove
        # identified temp files after the host is gone. Older builds used
        # anonymous mkstemp names, so give those the full retention period.
        pending = re.fullmatch(r'\.pending-(?:([a-f0-9]{32})-)?[a-z0-9_]{8}', path.name)
        if pending:
            sid = pending[1]
            try:
                if sid:
                    if path.with_name(sid + '.key').exists():
                        continue
                elif time.time() - path.lstat().st_mtime < RECORD_LIFETIME:
                    continue
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if path.suffix not in ('.exit', '.discard', '.screen') or not re.fullmatch('[a-f0-9]{32}', path.stem):
            continue
        try:
            if path.suffix == '.discard':
                if not path.with_suffix('.key').exists():
                    discard_checkpoint(path.with_suffix('.screen'))
                continue
            if path.suffix == '.screen':
                # Collect old orphan files even if exit recording failed.
                if (time.time() - path.lstat().st_mtime >= RECORD_LIFETIME
                        and not path.with_suffix('.key').exists()):
                    path.unlink(missing_ok=True)
                continue
            if path.is_symlink():
                continue
            stamp = path.stat().st_mtime
            if time.time() - stamp >= RECORD_LIFETIME:
                for suffix in ('.notice', '.screen', '.check'):
                    path.with_suffix(suffix).unlink(missing_ok=True)
                path.unlink()
                continue
            reason = path.read_text() if path.stat().st_size < 32 else ''
            if reason in ('lost', 'completed', 'expired', 'ended', 'failed', 'unverified', 'idle'):
                row = dict(id=path.stem, error=reason, outcome=reason, stamp=stamp)
                if reason in SCREEN_OUTCOMES and screen_available(path.with_suffix('.screen')):
                    row['saved_screen'] = True
                yield row
        except (OSError, UnicodeError):
            continue


def interactive_shell_args(argv):
    """Only plain shell launches can qualify for the idle shortcut."""
    if not argv:
        return False
    name = os.path.basename(argv[0]).lower().lstrip('-').removesuffix('.exe')
    if name in ('bash', 'zsh', 'sh', 'fish'):
        return all(arg in ('--login', '--interactive', '--noprofile', '--norc')
                   or re.fullmatch(r'-[ilf]+', arg) for arg in argv[1:])
    if name == 'cmd':
        return all(arg.lower() in ('/d', '/q') for arg in argv[1:])
    if name in ('pwsh', 'powershell'):
        return all(arg.lower() in ('-nologo', '-noprofile') for arg in argv[1:])
    return False


def end_args(info):
    args = dict(lease=info['lease'], expected=info['deadline'])
    if info.get('shell_only'):
        args['shell_output'] = info.get('last_output')
    for key in ('revision', 'jobs'):
        if key in info:
            args[key] = info[key]
    return args


def sessions(op='status', *, progress=None):
    def query(file):
        try:
            result = request(file.stem, op)
            return None if result.get('starting') else result
        except ERRORS as exc:
            if file.exists() and not retire_dead_host(file):
                return dict(id=file.stem, error=str(exc) or type(exc).__name__,
                            unresponsive=isinstance(exc, TimeoutError))
        return None

    files = []
    for file in directory().glob('*.key'):
        if file.with_suffix('.ordinary').exists():
            retire_dead_host(file)
        else:
            files.append(file)
    if len(files) < 2 or op != 'metrics':
        yield from filter(None, map(query, files))
        return
    # Limit simultaneous connections. Keep registry order for stable selections.
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=min(4, len(files))) as pool:
        tasks = [pool.submit(query, file) for file in files]
        if progress:
            for task in as_completed(tasks):
                if task.result():
                    progress(task.result())
        yield from filter(None, (task.result() for task in tasks))


def executable():
    if getattr(sys, 'frozen', False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).with_name('app.py').absolute())]


def prune_runtimes(root):
    """Only remove marked copies, and fail closed for unidentified hosts."""
    import psutil
    directory = root.parent
    try:
        keep = {root.resolve()}
        for file in directory.glob('*.key'):
            pid, created = json.loads(file.with_suffix('.owner').read_text())
            proc = psutil.Process(pid)
            if proc.create_time() != created:
                return
            keep.update(Path(proc.exe()).resolve().parents)
        lock = directory / 'tray.lock'
        if lock.exists():
            pid = int(lock.read_text().splitlines()[0])
            keep.update(Path(psutil.Process(pid).exe()).resolve().parents)
        for old in directory.glob('runtime-*'):
            marker = old / '.stellar-runtime'
            if (old.is_symlink() or old.resolve() in keep or marker.is_symlink()
                    or not marker.is_file() or time.time() - marker.stat().st_mtime < 86400):
                continue
            shutil.rmtree(old, ignore_errors=True)
    except (OSError, psutil.Error, ValueError, IndexError, TypeError, RuntimeError):
        return


def runtime():
    """Keep the complete frozen runtime outside the installer's replacement tree."""
    if not getattr(sys, 'frozen', False):
        return executable()
    exe = Path(sys.executable)
    src = exe.parents[2] if sys.platform == 'darwin' else exe.parent
    from app_updater import get_current_version
    version = re.sub(r'[^a-zA-Z0-9_.-]', '_', str(get_current_version()))
    root = private_dir() / ('runtime-' + version + '-' + str(exe.stat().st_mtime_ns))
    target = root / src.name / exe.relative_to(src)
    prune_runtimes(root)
    if not target.exists():
        staging = root.with_name('stage-' + secrets.token_hex(8))
        try:
            shutil.copytree(src, staging / src.name, symlinks=True)
            (staging / '.stellar-runtime').touch()
            try:
                staging.rename(root)
            except OSError:
                if not target.exists():
                    raise
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    return [str(target)]


def spawn(args):
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1')
    if '--session-host' in args:
        env['STELLAR_GUI_PATH'] = sys.executable
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=env, cwd=str(private_dir()),
                            start_new_session=not WINDOWS,
                            creationflags=0x08000000 if WINDOWS else 0)


def _zombie(process):
    # is_running() also reports exited processes waiting to be reaped.
    import psutil
    try:
        return process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False


class Host:
    def __init__(self, sid):
        self.sid = sid
        self.lock = threading.RLock()
        self.owner = None
        self.deadline = time.time() + 30
        self.finished = threading.Event()
        self.done = threading.Event()
        self.drained = threading.Event()
        self.ending = False
        self.stop_started = None
        self.force_stop = threading.Event()
        self.received_input = False
        self.tab_name = ''
        self.favorite = False
        self.capture = False
        self.cleanup_pending = False
        self.capture_seq = -1
        self.next_capture = 0
        self.idle_since = None
        self.idle_cpu = None
        self.idle_seq = None
        self.next_idle_check = 0
        self.lease = None
        self.detached_at = None
        self.detached_tick = None
        self.last_extend = None
        self.end_on_loss = False
        self.pending_master = None
        self.exit_pipe = None
        self.status = 0
        self.backend = None
        self.resync = False
        self.can_sync = False
        self.pending = 0
        self.policy_revision = 0
        self.seq = 0
        self.started = time.time()
        self.last_output = None
        self.last_output_tick = None
        self.tray = False
        self.notifications = True
        self.notify_exit = False

    def start(self, args):
        from terminal_backend import create_backend
        from terminal_sequences import TerminalSequenceBuffer
        from session_screen import new_screen
        self.ttl = args['ttl']
        if type(self.ttl) is not int or not 0 <= self.ttl <= 86400:
            raise ValueError('Invalid lifetime')
        self.end_on_loss = bool(args.get('ordinary'))
        self.title = args['title']
        self.cwd = args['cwd']
        self.tray = args.get('tray', False)
        self.decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.framer = TerminalSequenceBuffer()
        self.backend = create_backend(managed=True)
        self.backend.on_output = self.output
        self.backend.on_exit = self.exit
        if 'adopt' in args:
            import psutil
            from session_screen import restore
            self.process = psutil.Process(args['adopt'])
            if self.process.create_time() != args['created']:
                raise OSError('Terminal process changed')
            self.screen, self.stream = restore(args['frame'], *args['size'])
            self.decoder.setstate((bytes(args['partial']), 0))
            self.framer.feed(args['escape'])
            self.backend.prepare_adoption()
            return
        self.screen, self.stream = new_screen(*args['size'])
        if not self.backend.start(args['command'], self.cwd, *args['size']):
            raise OSError(self.backend.start_error or 'Cannot start terminal')
        import psutil
        self.process = psutil.Process(self.backend._child_pid)
        self.process.create_time()

    def exit(self, status):
        if self.exit_pipe is not None:
            # Only the original GUI can waitpid. After GUI exit the pipe
            # closes and the actual return code is no longer observable.
            import select
            try:
                if select.select([self.exit_pipe], [], [], 1)[0]:
                    data = os.read(self.exit_pipe, 32)
                    if data:
                        status = int(data)
            except (OSError, ValueError):
                pass
        self.status = status
        self.done.set()

    def output(self, data):
        with self.lock:
            text = self.framer.feed(self.decoder.decode(data))
            if not text:
                return
            from session_screen import feed
            self.screen.process_input_writer = None if self.owner else lambda x: self.backend.write(x.encode())
            try:
                feed(self.screen, self.stream, text)
            except (ValueError, IndexError, TypeError):
                from session_screen import new_screen
                self.screen, self.stream = new_screen(self.screen.columns, self.screen.lines)
            self.seq += 1
            self.last_output = time.time()
            self.last_output_tick = time.monotonic()
            if self.owner and not self.resync:
                encoded = text.encode()
                self.pending += len(encoded)
                if self.pending > LIMIT:
                    if self.can_sync:
                        # Keep the lease and replace stale deltas with one cell frame.
                        self.resync = True
                        self.owner.put((self.seq, b''))
                    else:
                        # Legacy readers cannot decode cell frames. Overload is
                        # never an intentional request to end a live task.
                        self.detach(overload=True)
                else:
                    self.owner.put((self.seq, encoded))

    def detach(self, *, overload=False):
        if self.owner:
            self.owner.put(None)
        self.owner = None
        self.lease = secrets.token_hex(16)
        self.detached_at = time.time()
        self.detached_tick = time.monotonic()
        self.last_extend = None
        if self.end_on_loss and not overload:
            self.ending = True
        self.deadline = time.time() + self.ttl if self.ttl else None
        self.notify_exit = self.tray and not self.done.is_set() and not self.ending
        if self.notify_exit:
            try:
                child = spawn(executable() + ['--session-tray'])
                threading.Thread(target=child.wait, daemon=True).start()
            except OSError:
                pass

    def discard_screen(self):
        self.capture = False
        self.cleanup_pending = True
        self.next_capture = time.monotonic() + 5
        discard_checkpoint(credential(self.sid).with_suffix('.screen'))
        self.cleanup_pending = False

    def checkpoint(self):
        if self.capture and self.capture_seq != self.seq:
            lines = [line.rstrip()[:1500] for line in self.screen.display[-100:]]
            save_local(self.sid, '.screen', lines)
            self.capture_seq = self.seq
        self.next_capture = time.monotonic() + 5

    def info(self, metrics=False):
        result = dict(id=self.sid, protocol=PROTOCOL, revision=self.policy_revision, lease=self.lease, title=self.title, cwd=self.cwd,
                      attached=self.owner is not None, ttl=self.ttl, deadline=self.deadline,
                      pid=self.process.pid, started=self.started, ending=self.ending,
                      host=os.getpid(), last_output=self.last_output,
                      detached_at=None if self.owner else self.detached_at)
        result.update(tab_name=self.tab_name, favorite=self.favorite, auto_idle=self.idle_since is not None,
                      capture=self.capture, features=['persistence_toggle', 'idle_deadline', 'capture', 'renew_cancels_idle'])
        if self.idle_since is not None:
            # Reproject monotonic time after sleep or a wall clock adjustment.
            result['idle_deadline'] = time.time() + (self.idle_since + IDLE_TIMEOUT - time.monotonic())
        if not self.owner and not self.ending:
            import psutil
            try:
                cwd = self.process.cwd()
                if os.path.isabs(cwd):
                    result['current_cwd'] = cwd
            except (psutil.Error, OSError, NotImplementedError):
                pass
        if self.stop_started is not None:
            result['can_force'] = time.monotonic() - self.stop_started >= 3 and not self.force_stop.is_set()
        if metrics:
            result['notifications'] = self.notifications
            import psutil
            from terminal_screen import INTERACTION_MARKERS
            now = time.monotonic()
            quiet = 0 if self.last_output_tick is None else now - self.last_output_tick
            if not self.owner and self.detached_tick is not None:
                result['idle_seconds'] = min(quiet, now - self.detached_tick)
            if self.last_output:
                # A new terminal may have only one prompt above many blank rows.
                lines = [line.lower() for line in self.screen.display if line.strip()]
                result['working'] = any('esc to interrupt' in line for line in lines[-8:])
                result['worked'] = any('worked for ' in line for line in lines[-15:])
                if quiet >= 1:
                    result['waiting'] = any(marker in line for line in lines[-15:]
                                            for marker in INTERACTION_MARKERS)
            try:
                processes = [self.process] + self.process.children(recursive=True)
                result['jobs'] = sorted(p.pid for p in processes)
                names = [p.name() for p in processes]
                result['program'] = next((n for n in names if n.lower().removesuffix('.exe')
                                          in ('codex', 'claude', 'ssh', 'gemini')), names[-1])
                if len(processes) == 1 and self.process.name().lower() in (
                        'bash', 'zsh', 'sh', 'fish', 'cmd.exe', 'pwsh.exe', 'powershell.exe'):
                    result['shell_only'] = True
                    # Silence alone does not distinguish a prompt from a shell builtin (e.g. read).
                    cursor = self.screen.cursor
                    line = self.screen.display[cursor.y].rstrip()
                    result['prompt'] = False
                    if re.search(r'[$%#❯➜>]$', line):
                        try:
                            result['prompt'] = interactive_shell_args(self.process.cmdline())
                        except psutil.Error:
                            # Unverifiable shells stay unselected. Still collect resource metrics.
                            pass
                result.update(rss=sum(p.memory_info().rss for p in processes),
                              cpu_time=sum(sum(p.cpu_times()[:2]) for p in processes))
            except psutil.Error:
                pass
        if metrics and not self.owner and not self.ending:
            # A prompt alone can be misleading (e.g. a shell builtin reading input).
            result['idle_verified'] = bool(
                not self.received_input and result.get('prompt') and not result.get('waiting')
                and not result.get('working') and self.last_output
                and quiet >= 5 and result.get('jobs') == [result['pid']])
        return result

    def action(self, args):
        op = args['op']
        if op in ('status', 'metrics'):
            return self.info(op == 'metrics')
        if op == 'force':
            if (self.owner or not self.lease or args.get('lease') != self.lease or not self.ending
                    or self.stop_started is None or time.monotonic() - self.stop_started < 3
                    or self.force_stop.is_set()):
                raise OSError('Session cannot be forced to stop')
            self.force_stop.set()
            return dict(ending=True)
        if self.ending or self.done.is_set():
            raise OSError('Session ending')
        if op in ('rename', 'favorite', 'auto_idle', 'capture'):
            if self.owner or not self.lease or args.get('lease') != self.lease:
                raise OSError('Background session changed')
            if op == 'rename':
                name = args['name']
                if not isinstance(name, str) or len(name) > 128 or any(not c.isprintable() for c in name):
                    raise ValueError('Invalid terminal name')
                self.tab_name = name.strip()
            else:
                enabled = args.get('enabled')
                if type(enabled) is not bool:
                    raise ValueError('Invalid setting')
                if op == 'capture':
                    if enabled:
                        if self.cleanup_pending:
                            self.discard_screen()
                        self.capture = True
                        self.capture_seq = -1
                        try:
                            self.checkpoint()
                        except OSError:
                            self.capture = False
                            raise
                    else:
                        self.discard_screen()
                elif op == 'favorite':
                    self.favorite = enabled
                elif 'revision' in args and self.policy_revision != args['revision']:
                    raise OSError('Session policy changed')
                elif enabled:
                    info = self.info(True)
                    if not info.get('idle_verified') or 'cpu_time' not in info:
                        raise OSError('Shell is no longer idle')
                    self.idle_since = time.monotonic()
                    self.next_idle_check = 0
                    self.idle_cpu = info['cpu_time']
                    self.idle_seq = self.seq
                else:
                    self.idle_since = None
                if op == 'auto_idle':
                    self.policy_revision += 1
            return self.info()
        if op == 'notifications':
            if self.owner or not self.lease or args.get('lease') != self.lease or type(args.get('enabled')) is not bool:
                raise ValueError('Invalid notification request')
            self.notifications = args['enabled']
            return self.info()
        if op == 'probe':
            from session_screen import snapshot
            return dict(protocol=PROTOCOL, screen=snapshot(self.screen))
        if op == 'preview':
            return dict(lines=self.screen.display)
        if op == 'renew':
            ttl = int(args['ttl'])
            if ttl not in (0, 1800, 7200, 28800, 86400):
                raise ValueError('Invalid duration')
            if 'expected' in args and args['expected'] != self.deadline:
                if args.get('extend') and self.last_extend == (args['expected'], ttl, self.deadline):
                    return self.info()
                raise OSError('Deadline changed. Refresh and retry.')
            if not args.get('extend'):
                if self.ttl == ttl:
                    if self.idle_since is not None:
                        self.idle_since = None
                        self.policy_revision += 1
                    return self.info()
                self.ttl = ttl
                self.last_extend = None
            elif self.owner or not self.deadline or not ttl:
                raise OSError('Not a timed background session')
            else:
                if ('expected' not in args and self.last_extend and self.last_extend[1] == ttl
                        and time.monotonic() - self.extended_at < 1):
                    return self.info()
                self.last_extend = (self.deadline, ttl, self.deadline + ttl)
                self.extended_at = time.monotonic()
            self.idle_since = None
            self.policy_revision += 1
            if not self.owner:
                base = self.deadline if args.get('extend') and self.deadline else time.time()
                self.deadline = base + ttl if ttl else None
            return self.info()
        if op == 'end' and not self.owner:
            if args.get('idle_only') and not self.info(True).get('idle_verified'):
                raise OSError('Shell activity changed. Review before stopping.')
            if ('expected' in args and args['expected'] != self.deadline
                    or 'revision' in args and args['revision'] != self.policy_revision
                    or 'shell_output' in args and args['shell_output'] != self.last_output
                    or 'jobs' in args and args['jobs'] != self.info(True).get('jobs')):
                raise OSError('Session changed. Review before stopping.')
            self.stop_started = time.monotonic()
            self.ending = True
            return dict(ending=True)
        raise OSError('Session busy or unknown operation')

    def serve(self, c, args):
        from session_screen import snapshot
        owner = None
        writer = None
        try:
            if args is None:
                try:
                    authenticate(c, self.key, server=True)
                except ERRORS:
                    return
                if not c.poll(5):
                    return
                args = receive(c)
            with self.lock:
                if self.deadline is not None and time.time() >= self.deadline and not self.owner:
                    raise OSError('Session expired')
                if args.get('lease') is not None and (self.owner or args['lease'] != self.lease):
                    raise OSError('Background session changed')
                if args['op'] != 'attach':
                    reply = self.action(args)
                else:
                    if self.owner or self.ending or self.done.is_set() or args['protocol'] != PROTOCOL:
                        raise OSError('Session unavailable or already attached')
                    if self.capture or self.cleanup_pending:
                        self.discard_screen()
                    self.lease = None
                    self.idle_since = None
                    self.notify_exit = False
                    owner = self.owner = queue.SimpleQueue()
                    self.can_sync = args.get("cell_sync") is True
                    self.resync = False
                    self.pending = 0
                    self.drained.clear()
                    self.deadline = None
                    reply = dict(info=self.info(), seq=self.seq,
                                 screen=None if self.pending_master is not None else snapshot(self.screen))
            send(c, reply)
            if owner is None:
                return
            writer = threading.Thread(target=self.pump, args=(c, owner), daemon=True)
            writer.start()
            while True:
                packet = c.recv_bytes(LIMIT + 1)
                with self.lock:
                    if self.owner is not owner:
                        break
                    if self.pending_master is not None:
                        if packet != b'A':
                            break
                        self.backend.adopt_master(self.pending_master, self.process)
                        self.pending_master = None
                    elif packet[:1] == b'W':
                        self.received_input = True
                        if not self.backend.write(packet[1:]):
                            break
                    elif packet[:1] == b'T':
                        self.tab_name = packet[1:].decode('utf-8', 'replace')[:512]
                    elif packet == b'C':
                        self.end_on_loss = True
                    elif packet[:1] == b'P':
                        ttl = int(packet[1:])
                        if not 0 <= ttl <= 86400:
                            raise ValueError('Invalid lifetime')
                        self.ttl = ttl
                        self.end_on_loss = False
                        self.policy_revision += 1
                    elif packet[:1] == b'R':
                        cols, rows = json.loads(packet[1:])
                        self.screen.resize(lines=rows, columns=cols)
                        self.backend.resize(cols, rows)
                    else:
                        if packet == b'E':
                            self.ending = True
                        break
        except ERRORS as exc:
            if owner is None:
                try:
                    send(c, dict(error=str(exc)))
                except ERRORS:
                    pass
        finally:
            with self.lock:
                if owner is not None and self.owner is owner:
                    if self.pending_master is not None:
                        # No commit. The original reader may safely continue.
                        owner.put(None)
                        self.owner = None
                        self.done.set()
                    else:
                        self.detach()
            # The writer can be inside send_bytes with a cached descriptor.
            # Never let accept() reuse that descriptor for a new handshake.
            # Join only this connection's writer, outside the session lock.
            if writer is not None:
                writer.join()
            c.close()

    def pump(self, c, owner):
        try:
            while True:
                item = owner.get()
                if item is None:
                    c.send_bytes(b'X' + str(self.status).encode())
                    self.drained.set()
                    return
                seq, data = item
                frame = None
                with self.lock:
                    if owner is not self.owner:
                        break
                    if self.resync:
                        from session_screen import snapshot
                        seq = self.seq
                        frame = snapshot(self.screen)
                        while not owner.empty():
                            if owner.get_nowait() is None:
                                owner.put(None)
                                break
                        self.pending = 0
                        self.resync = False
                    else:
                        self.pending -= len(data)
                if frame is not None:
                    data = json.dumps(frame, ensure_ascii=False).encode()
                c.send_bytes((b'S' if frame is not None else b'O') + seq.to_bytes(8, 'big') + data)
            c.send_bytes(b"X-1")
        except ERRORS:
            pass

    def accept(self, listener):
        while not self.finished.is_set():
            try:
                c = listener.accept()
            except (OSError, EOFError):
                if self.finished.wait(.1):
                    return
                continue
            threading.Thread(target=self.serve, args=(c, None), daemon=True).start()

    def idle_due(self, now):
        # Called under lock. Cancel on activity, reattachment or incomplete metrics.
        if self.idle_since is None or now < self.next_idle_check:
            return False
        deadline = self.idle_since + IDLE_TIMEOUT
        self.next_idle_check = min(now + 10, deadline)
        info = self.info(True)
        if (not info.get('idle_verified') or info.get('cpu_time') != self.idle_cpu
                or self.seq != self.idle_seq):
            self.idle_since = None
            return False
        return now >= deadline

    def run(self, listener):
        # Fork on the host main thread before creating any server threads.
        # The registry is visible before the launching GUI connects. A
        # concurrent refresh must never consume the one launch request.
        while True:
            c = listener.accept()
            try:
                authenticate(c, self.key, server=True)
                if not c.poll(10):
                    c.close()
                    continue
                args = receive(c)
                if args.get('op') == 'launch':
                    break
                # A GUI started from source before an update can still send
                # its launch parameters in the first attach message.
                if args.get('op') == 'attach' and (args.get('command') or 'adopt' in args):
                    break
                if args.get('op') in ('status', 'metrics'):
                    send(c, dict(id=self.sid, starting=True))
                else:
                    send(c, dict(error='Terminal is starting'))
            except ERRORS:
                c.close()
                continue
            c.close()
        self.watchdog.cancel()
        self.watchdog.join()
        try:
            # A prepared handoff may be cancelled before the screen is sent.
            if args['op'] == 'launch':
                if not c.poll(10):
                    c.close()
                    return
                args = receive(c)
            if 'adopt' in args:
                from multiprocessing.reduction import recv_handle
                if not c.poll(5):
                    raise TimeoutError('Missing terminal handle')
                self.pending_master = recv_handle(c)
                os.set_inheritable(self.pending_master, False)
                if not c.poll(5):
                    raise TimeoutError('Missing exit pipe')
                self.exit_pipe = recv_handle(c)
                os.set_inheritable(self.exit_pipe, False)
            self.start(args)
        except EOFError:
            c.close()
            return
        except Exception as exc:
            try:
                send(c, dict(error=str(exc)))
            finally:
                c.close()
            return
        threading.Thread(target=self.serve, args=(c, args), daemon=True).start()
        threading.Thread(target=self.accept, args=(listener,), daemon=True).start()
        expired = idle = False
        while not self.done.wait(.1):
            with self.lock:
                if (self.capture or self.cleanup_pending) and time.monotonic() >= self.next_capture:
                    try:
                        if self.cleanup_pending:
                            self.discard_screen()
                        else:
                            self.checkpoint()
                    except OSError:
                        self.next_capture = time.monotonic() + 30
                expired = self.deadline is not None and time.time() >= self.deadline
                idle = not self.ending and not expired and self.idle_due(time.monotonic())
                if self.ending or expired or idle:
                    self.ending = True
                    break
        verified = self.pending_master is not None or not self.ending or self.terminate()
        self.finished.set()
        with self.lock:
            if self.owner:
                self.owner.put(None)
        if self.owner:
            self.drained.wait(.5)
        if not verified:
            self.outcome = 'unverified'
        elif idle:
            self.outcome = 'idle'
        elif self.ending:
            self.outcome = 'expired' if expired else 'ended'
        elif self.exit_pipe is not None and self.status == -1:
            self.outcome = 'unverified'
        else:
            self.outcome = 'completed' if self.status == 0 else 'failed'
        if self.capture and self.outcome in ('failed', 'unverified'):
            try:
                self.checkpoint()
            except OSError:
                pass

    def terminate(self):
        import psutil
        inspected = True
        try:
            children = self.process.children(recursive=True)
        except psutil.Error:
            inspected = False
            children = []
        tasks = children + [self.process]

        def unverified():
            try:
                save_local(self.sid, '.check', dict(complete=inspected,
                           tasks=[(p.pid, p.create_time()) for p in tasks]))
            except (psutil.Error, OSError, TypeError):
                pass
            return False
        for p in tasks:
            try:
                p.terminate()
            except psutil.Error:
                pass
        # Poll without waitpid: the PTY reader is the only child reaper.
        until = time.monotonic() + 15
        hung_up = False
        while time.monotonic() < until:
            alive = [p for p in tasks if p.is_running() and not _zombie(p)]
            if not alive:
                return inspected or unverified()
            # Interactive shells often ignore TERM. Once their jobs have
            # finished, give the shell the normal terminal hangup signal.
            # Never signal a process group or cut short a job's grace period.
            if not WINDOWS and not hung_up and alive == [self.process]:
                hung_up = True
                try:
                    argv = self.process.cmdline()
                    if (self.process.name() in ('sh', 'bash', 'zsh', 'fish')
                            and interactive_shell_args(argv)
                            and not self.process.children()):
                        self.process.send_signal(signal.SIGHUP)
                except psutil.Error:
                    pass
            if self.force_stop.wait(.05):
                break
        for p in tasks:
            try:
                if p.is_running():
                    p.kill()
            except psutil.Error:
                pass
        # The PTY reader owns waitpid. Check the original psutil identities only.
        until = time.monotonic() + 1
        while any(p.is_running() and not _zombie(p) for p in tasks):
            if time.monotonic() >= until:
                return unverified()
            time.sleep(.025)
        return inspected or unverified()


def _abandon(file):
    file.unlink(missing_ok=True)
    file.with_suffix('.owner').unlink(missing_ok=True)
    file.with_suffix('.ordinary').unlink(missing_ok=True)
    os._exit(1)


def run_host(sid):
    file = credential(sid)
    host = Host(sid)
    import psutil
    owner = file.with_suffix('.owner')
    host.key = file.read_bytes()
    if len(host.key) != 32:
        raise ValueError('Invalid credential')
    with owner.open('x') as f:
        json.dump([os.getpid(), psutil.Process().create_time()], f)
    try:
        if not WINDOWS:
            old_mask = os.umask(0o077)
        with Listener(address(sid), backlog=16) as listener:
            if not WINDOWS:
                os.umask(old_mask)
            # Abandon an incomplete launch if the original GUI disappeared.
            watchdog = threading.Timer(30, lambda: _abandon(file))
            watchdog.daemon = True
            watchdog.start()
            host.watchdog = watchdog
            host.run(listener)
    finally:
        try:
            if host.backend:
                host.backend.stop()
        finally:
            if host.exit_pipe is not None:
                os.close(host.exit_pipe)
            if host.pending_master is not None:
                os.close(host.pending_master)
            elif getattr(host, 'process', None) and not file.with_suffix('.ordinary').exists():
                record_exit(file, getattr(host, "outcome", "lost"),
                            notify=host.notify_exit and host.notifications)
            file.unlink(missing_ok=True)
            owner.unlink(missing_ok=True)
            file.with_suffix(".ordinary").unlink(missing_ok=True)


class ManagedBackend:
    """The connection itself is the write lease. A lost lease never retries input."""
    def __init__(self, *, sid=None, title='', ttl=DEFAULT_TTL, tray=True, lease=None, ordinary=False):
        self.lease = lease
        self.sid = sid or secrets.token_hex(16)
        self.existing = bool(sid)
        self.title, self.ttl, self.tray = title, ttl, tray
        self.is_running = False
        self.start_error = ''
        self.on_output = self.on_exit = self.on_frame = None
        self.channel = None
        self.keep = not ordinary
        self.ordinary = ordinary
        self.can_toggle = False
        self.write_lock = threading.Lock()
        self.cancelled = threading.Event()
        self.initial = None
        self.listening = False

    def prepare(self):
        if self.existing:
            c = connect(self.sid)
        else:
            exe = runtime()
            if self.cancelled.is_set():
                raise OSError("Cancelled")
            file = credential(self.sid)
            if self.ordinary:
                reserve_session(file, ordinary=True)
            else:
                reserve_session(file)
            try:
                child = spawn(exe + ['--session-host', self.sid])
                threading.Thread(target=child.wait, daemon=True).start()
                until = time.monotonic() + 15
                while True:
                    try:
                        c = connect(self.sid)
                        # Claim the launch before pausing a live PTY. A later
                        # EOF now belongs to the launcher, not a status poll.
                        send(c, dict(op='launch'))
                        break
                    except (OSError, EOFError):
                        if child.poll() is not None or time.monotonic() >= until:
                            raise OSError('Terminal host failed to start')
                        time.sleep(.03)
            except Exception:
                file.unlink(missing_ok=True)
                file.with_suffix(".ordinary").unlink(missing_ok=True)
                raise
        self.channel = c

    def start(self, command, cwd, cols, rows, *, adoption=None, handles=()):
        try:
            if self.channel is None:
                self.prepare()
            c = self.channel
            if self.cancelled.is_set():
                c.close()
                return False
            send(c, dict(op='attach', protocol=PROTOCOL, lease=self.lease,
                         cell_sync=self.on_frame is not None or adoption is not None,
                         command=command, cwd=cwd,
                         title=self.title, ttl=self.ttl, tray=self.tray, size=[cols, rows],
                         ordinary=self.ordinary, **(adoption or {})))
            if adoption is not None:
                from multiprocessing.reduction import send_handle
                for fd in handles:
                    send_handle(c, fd, None)
            if not c.poll(15):
                raise TimeoutError('Terminal host timed out')
            reply = receive(c)
            if 'error' in reply:
                raise OSError(reply['error'])
            info = reply['info']
            self._child_pid = info['pid']
            self.host_pid = info['host']
            self.title, self.ttl = info['title'], info['ttl']
            self.can_toggle = 'persistence_toggle' in info.get('features', ())
            self.can_name = 'tab_name' in info
            self.initial = reply['screen']
            self.seq = reply['seq']
            self.is_running = True
            if self.cancelled.is_set():
                self.stop(detach=self.existing)
                return False
            return True
        except Exception as exc:
            self.start_error = str(exc)
            if self.channel:
                self.channel.close()
            return False

    def listen(self):
        self.listening = True
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        status = -1
        try:
            while self.is_running:
                packet = self.channel.recv_bytes()
                if packet[:1] == b'X':
                    status = int(packet[1:])
                    break
                if packet[:1] == b'S':
                    callback = self.on_frame
                    seq = int.from_bytes(packet[1:9], 'big')
                    if callback is None or seq <= self.seq:
                        break
                    self.seq = seq
                    callback(json.loads(packet[9:]))
                    continue
                if packet[:1] != b'O' or int.from_bytes(packet[1:9], 'big') != self.seq + 1:
                    break
                self.seq += 1
                callback = self.on_output
                if callback:
                    callback(packet[9:])
        except ERRORS:
            pass
        finally:
            with self.write_lock:
                self.is_running = False
                self.channel.close()
            callback = self.on_exit
            if callback:
                callback(status)

    def transmit(self, packet):
        try:
            with self.write_lock:
                if not self.is_running:
                    return False
                self.channel.send_bytes(packet)
                return True
        except ERRORS:
            return False

    def write(self, data):
        return self.transmit(b'W' + data)

    def resize(self, cols, rows):
        return self.transmit(b'R' + json.dumps([cols, rows]).encode())

    def set_persistence(self, ttl):
        """None means end on close. Only send P to hosts advertising support."""
        if ttl is None:
            if not self.transmit(b'C'):
                raise OSError('Host disconnected')
            self.keep = False
            try:
                credential(self.sid).with_suffix('.ordinary').touch()
                self.ordinary = True
            except OSError:
                pass  # The live channel still enforces end on close.
            return
        if not self.can_toggle or type(ttl) is not int or not 0 <= ttl <= 86400:
            raise OSError('Unsupported persistence request')
        if self.ordinary:
            reserve_session(credential(self.sid), promote=True)
        if not self.transmit(b'P' + str(ttl).encode()):
            if self.ordinary and credential(self.sid).exists():
                credential(self.sid).with_suffix('.ordinary').touch()
            raise OSError('Host disconnected')
        self.ordinary = False
        self.keep, self.ttl = True, ttl

    def set_tab_name(self, name):
        # An unknown packet detaches old hosts, so negotiate via the attach reply.
        if self.is_running and getattr(self, 'can_name', False):
            self.transmit(b'T' + name[:512].encode('utf-8'))

    def stop(self, *, detach=False):
        self.cancelled.set()
        if self.is_running:
            self.transmit(b'D' if detach and self.keep else b'E')
            self.is_running = False
            if not self.listening:
                self.channel.close()


def original_app():
    if getattr(sys, 'frozen', False):
        return [os.environ.get('STELLAR_GUI_PATH', sys.executable)]
    return executable()


def cli(argv):
    import argparse
    parser = argparse.ArgumentParser(prog='stellar --sessions')
    parser.add_argument('operation', choices=['list', 'end', 'extend', 'preview'], default='list', nargs='?')
    parser.add_argument('sid', nargs='?')
    args = parser.parse_args(argv)
    if args.operation == 'list':
        result = list(sessions())
    elif not args.sid:
        parser.error('session id required')
    elif args.operation == 'extend':
        result = request(args.sid, 'renew', ttl=7200, extend=True)
    else:
        result = request(args.sid, args.operation)
    print(json.dumps(result, indent=2, ensure_ascii=False))


def probe(ids):
    """Read-only decoder check for an incoming application, never acquire control."""
    from session_screen import restore
    try:
        for sid in ids:
            data = request(sid, 'probe')
            if data['protocol'] != PROTOCOL:
                return 1
            restore(data['screen'], *data['screen']['size'])
        return 0
    except Exception:
        return 1
