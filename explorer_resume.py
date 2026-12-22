"""Restart interrupted local file copies. Partial data stays on the target volume."""
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from PyQt6.QtCore import QLockFile, QStandardPaths

from ssh_process_io import check_transfer_cancelled


MIN_BYTES = 16 * 1024 * 1024
_BLOCK = 1024 * 1024


def _manifest(src, dst):
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericCacheLocation)
    if not base:
        raise OSError("No cache directory")
    key = hashlib.sha256(os.fsencode(src) + b'\0' + os.fsencode(dst)).hexdigest()
    return Path(base) / 'stellar-smart-terminal' / 'copies' / key


def _identity(info):
    return [info.st_dev, info.st_ino, getattr(info, 'st_birthtime_ns', None)]


def _valid_partial(record, parent):
    name = record['folder']
    if not name.startswith('.stellar-copy-') or Path(name).name != name:
        return None
    folder = parent / name
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or _identity(info) != record['directory']:
        return None
    file = (folder / 'incoming').lstat()
    if not stat.S_ISREG(file.st_mode) or file.st_nlink != 1 or _identity(file) != record['file']:
        return None
    return folder, file.st_size


def _read(path, parent):
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        if _identity(parent.stat()) == record['parent']:
            valid = _valid_partial(record, parent)
            if valid:
                return record, *valid
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        pass
    return None


def partial_bytes(src, dst, version):
    if version[3] < MIN_BYTES or not stat.S_ISREG(version[2]):
        return 0
    try:
        existing = _read(_manifest(src, dst), Path(dst).parent)
        if existing and existing[0].get('source') == list(version):
            return min(version[3], existing[2])
    except OSError:
        pass
    return 0


class RestartableCopy:
    """One writer per source/destination pair. Never adopt a user-named file."""

    def __init__(self, src, dst, version):
        self.src = src
        self.parent = Path(dst).parent
        self.version = list(version)
        self.path = _manifest(src, dst)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = QLockFile(str(self.path) + '.lock')
        self.lock.setStaleLockTime(0)
        self.record = None
        self.saved = False

    def acquire(self):
        if not self.lock.tryLock(0):
            raise FileExistsError(self.src)
        existing = _read(self.path, self.parent)
        if existing:
            record, folder, size = existing
            if record.get('source') == self.version and size <= self.version[3]:
                self.record = record
                self.saved = True
                return str(folder)
            # Retire only the exact partial we created. Never recurse into
            # an old workspace or remove unrelated entries.
            (folder / 'incoming').unlink()
            try:
                folder.rmdir()
            except OSError:
                pass
        return tempfile.mkdtemp(prefix='.stellar-copy-', dir=self.parent)

    def _save(self, folder, fd):
        record = dict(source=self.version, parent=_identity(self.parent.stat()),
                      folder=folder.name, directory=_identity(folder.lstat()),
                      file=_identity(os.fstat(fd)))
        self.record = record
        name = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False, mode='w',
                                             encoding='utf-8') as temp:
                name = temp.name
                json.dump(record, temp)
            os.replace(temp.name, self.path)
            self.saved = True
        except OSError:
            # A read-only/full metadata cache must not prevent a normal copy.
            if name:
                try:
                    os.unlink(name)
                except OSError:
                    pass

    def copy(self, incoming, report):
        folder = Path(incoming).parent
        flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
        if not self.record:
            flags |= os.O_CREAT | os.O_EXCL
        with open(self.src, 'rb') as source, os.fdopen(os.open(incoming, flags, 0o600), 'r+b') as out:
            info = os.fstat(out.fileno())
            if not self.record:
                self._save(folder, out.fileno())
            elif _identity(info) != self.record['file'] or info.st_nlink != 1:
                raise FileExistsError(incoming)
            # An interrupted write may end mid-block. Compare the complete
            # prefix, not just the length, before appending anything.
            remaining = info.st_size
            while remaining:
                check_transfer_cancelled()
                length = min(_BLOCK, remaining)
                buf = source.read(length)
                if len(buf) != length or out.read(length) != buf:
                    out.seek(0)
                    out.truncate()
                    source.seek(0)
                    break
                remaining -= length
            if out.tell():
                report(out.tell())
            while True:
                check_transfer_cancelled()
                buf = source.read(_BLOCK)
                if not buf:
                    break
                out.write(buf)
                report(len(buf))
            out.flush()
            os.fsync(out.fileno())

    def verify(self, staging):
        valid = _valid_partial(self.record, self.parent)
        if not valid or valid != (Path(staging), self.version[3]):
            raise FileExistsError(staging)

    def retire(self, staging):
        # Published files no longer reside in staging. Only remove known
        # partial data and empty directories, never arbitrary cache contents.
        incoming = Path(staging) / 'incoming'
        if self.record and incoming.exists() and _valid_partial(self.record, self.parent):
            incoming.unlink()
        os.rmdir(staging)

    def finish(self, keep):
        try:
            if not keep:
                self.path.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            self.lock.unlock()
