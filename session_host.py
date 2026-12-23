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
import shutil
import subprocess
import sys
import threading
import time

PROTOCOL = 1
DEFAULT_TTL = 8 * 3600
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
        return True
    except (OSError, ValueError, TypeError, psutil.Error):
        return False


def sessions(op='status'):
    for file in directory().glob('*.key'):
        try:
            yield request(file.stem, op)
        except ERRORS as exc:
            if file.exists() and not retire_dead_host(file):
                yield dict(id=file.stem, error=str(exc))


def executable():
    if getattr(sys, 'frozen', False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).with_name('app.py').absolute())]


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
    # Only clean old private copies when no live host or tray references them.
    if not any(private_dir().glob('*.key')) and not (private_dir() / 'tray.lock').exists():
        for old in private_dir().glob('runtime-*'):
            if old != root and not old.is_symlink() and (old / '.stellar-runtime').is_file():
                shutil.rmtree(old, ignore_errors=True)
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


class Host:
    def __init__(self, sid):
        self.sid = sid
        self.lock = threading.RLock()
        self.owner = None
        self.deadline = time.time() + 30
        self.done = threading.Event()
        self.drained = threading.Event()
        self.ending = False
        self.end_on_loss = False
        self.status = 0
        self.backend = None
        self.pending = 0
        self.seq = 0
        self.started = time.time()
        self.last_output = None
        self.tray = False

    def start(self, args):
        from terminal_backend import create_backend
        from terminal_sequences import TerminalSequenceBuffer
        from session_screen import new_screen
        self.ttl = args['ttl']
        if type(self.ttl) is not int or not 0 <= self.ttl <= 86400:
            raise ValueError('Invalid lifetime')
        self.title = args['title']
        self.cwd = args['cwd']
        self.tray = args.get('tray', False)
        self.decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.framer = TerminalSequenceBuffer()
        self.screen, self.stream = new_screen(*args['size'])
        self.backend = create_backend()
        self.backend.on_output = self.output
        self.backend.on_exit = self.exit
        if not self.backend.start(args['command'], self.cwd, *args['size']):
            raise OSError(self.backend.start_error or 'Cannot start terminal')
        import psutil
        self.process = psutil.Process(self.backend._child_pid)
        self.process.create_time()

    def exit(self, status):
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
            if self.owner:
                encoded = text.encode()
                self.pending += len(encoded)
                if self.pending > LIMIT:
                    # A stalled GUI must not block PTY reads. Resync on reattach.
                    self.detach()
                else:
                    self.owner.put((self.seq, encoded))

    def detach(self):
        if self.owner:
            self.owner.put(None)
        self.owner = None
        if self.end_on_loss:
            self.ending = True
        self.deadline = time.time() + self.ttl if self.ttl else None
        if self.tray and not self.done.is_set() and not self.ending:
            try:
                child = spawn(executable() + ['--session-tray'])
                threading.Thread(target=child.wait, daemon=True).start()
            except OSError:
                pass

    def info(self, metrics=False):
        result = dict(id=self.sid, protocol=PROTOCOL, title=self.title, cwd=self.cwd,
                      attached=self.owner is not None, ttl=self.ttl, deadline=self.deadline,
                      pid=self.process.pid, started=self.started, ending=self.ending,
                      host=os.getpid(), last_output=self.last_output)
        if metrics:
            import psutil
            try:
                processes = [self.process] + self.process.children(recursive=True)
                result['rss'] = sum(p.memory_info().rss for p in processes)
                result['cpu_time'] = sum(sum(p.cpu_times()[:2]) for p in processes)
            except psutil.Error:
                pass
        return result

    def action(self, args):
        op = args['op']
        if op in ('status', 'metrics'):
            return self.info(op == 'metrics')
        if self.ending or self.done.is_set():
            raise OSError('Session ending')
        if op == 'probe':
            from session_screen import snapshot
            return dict(protocol=PROTOCOL, screen=snapshot(self.screen))
        if op == 'preview':
            return dict(lines=self.screen.display)
        if op == 'renew':
            ttl = int(args['ttl'])
            if ttl not in (0, 1800, 7200, 28800, 86400):
                raise ValueError('Invalid duration')
            if not args.get('extend'):
                self.ttl = ttl
            elif self.owner or not self.deadline:
                raise OSError('Not a timed background session')
            if not self.owner:
                base = self.deadline if args.get('extend') and self.deadline else time.time()
                self.deadline = base + ttl if ttl else None
            return self.info()
        if op == 'end' and not self.owner:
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
                if args['op'] != 'attach':
                    reply = self.action(args)
                else:
                    if self.owner or self.ending or self.done.is_set() or args['protocol'] != PROTOCOL:
                        raise OSError('Session unavailable or already attached')
                    owner = self.owner = queue.SimpleQueue()
                    self.pending = 0
                    self.drained.clear()
                    self.deadline = None
                    reply = dict(info=self.info(), seq=self.seq, screen=snapshot(self.screen))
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
                    if packet[:1] == b'W':
                        if not self.backend.write(packet[1:]):
                            break
                    elif packet == b'C':
                        self.end_on_loss = True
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
                c.send_bytes(b'O' + seq.to_bytes(8, 'big') + data)
                with self.lock:
                    if owner is self.owner:
                        self.pending -= len(data)
        except ERRORS:
            pass

    def accept(self, listener):
        while not self.done.is_set():
            try:
                c = listener.accept()
            except (OSError, EOFError):
                if self.done.wait(.1):
                    return
                continue
            threading.Thread(target=self.serve, args=(c, None), daemon=True).start()

    def run(self, listener):
        # Fork on the host main thread before creating any server threads.
        c = authenticate(listener.accept(), self.key, server=True)
        self.watchdog.cancel()
        self.watchdog.join()
        try:
            if not c.poll(10):
                c.close()
                return
            args = receive(c)
            self.start(args)
        except Exception as exc:
            send(c, dict(error=str(exc)))
            c.close()
            return
        threading.Thread(target=self.serve, args=(c, args), daemon=True).start()
        threading.Thread(target=self.accept, args=(listener,), daemon=True).start()
        while not self.done.wait(.1):
            with self.lock:
                expired = self.deadline is not None and time.time() >= self.deadline
                if self.ending or expired:
                    self.ending = True
                    break
        if self.ending:
            self.terminate()
        with self.lock:
            if self.owner:
                self.owner.put(None)
        if self.owner:
            self.drained.wait(.5)

    def terminate(self):
        import psutil
        try:
            children = self.process.children(recursive=True)
        except psutil.Error:
            children = []
        tasks = children + [self.process]
        for p in tasks:
            try:
                p.terminate()
            except psutil.Error:
                pass
        # Poll without waitpid: the PTY reader is the only child reaper.
        until = time.monotonic() + 15
        while time.monotonic() < until and any(p.is_running() for p in tasks):
            time.sleep(.1)
        for p in tasks:
            try:
                if p.is_running():
                    p.kill()
            except psutil.Error:
                pass


def _abandon(file):
    file.unlink(missing_ok=True)
    file.with_suffix('.owner').unlink(missing_ok=True)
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
        if host.backend:
            host.backend.stop()
        file.unlink(missing_ok=True)
        owner.unlink(missing_ok=True)


class ManagedBackend:
    """The connection itself is the write lease. A lost lease never retries input."""
    def __init__(self, *, sid=None, title='', ttl=DEFAULT_TTL, tray=True):
        self.sid = sid or secrets.token_hex(16)
        self.existing = bool(sid)
        self.title, self.ttl, self.tray = title, ttl, tray
        self.is_running = False
        self.start_error = ''
        self.on_output = self.on_exit = None
        self.channel = None
        self.keep = True
        self.write_lock = threading.Lock()
        self.cancelled = threading.Event()
        self.initial = None
        self.listening = False

    def start(self, command, cwd, cols, rows):
        try:
            if self.existing:
                c = connect(self.sid)
            else:
                exe = runtime()
                if self.cancelled.is_set():
                    return False
                file = credential(self.sid)
                with file.open('xb') as f:
                    f.write(secrets.token_bytes(32))
                try:
                    child = spawn(exe + ['--session-host', self.sid])
                    threading.Thread(target=child.wait, daemon=True).start()
                    until = time.monotonic() + 15
                    while True:
                        try:
                            c = connect(self.sid)
                            break
                        except (OSError, EOFError):
                            if child.poll() is not None or time.monotonic() >= until:
                                raise OSError('Terminal host failed to start')
                            time.sleep(.03)
                except Exception:
                    file.unlink(missing_ok=True)
                    raise
            self.channel = c
            if self.cancelled.is_set():
                c.close()
                return False
            send(c, dict(op='attach', protocol=PROTOCOL, command=command, cwd=cwd,
                         title=self.title, ttl=self.ttl, tray=self.tray, size=[cols, rows]))
            if not c.poll(15):
                raise TimeoutError('Terminal host timed out')
            reply = receive(c)
            if 'error' in reply:
                raise OSError(reply['error'])
            info = reply['info']
            self._child_pid = info['pid']
            self.title, self.ttl = info['title'], info['ttl']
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
