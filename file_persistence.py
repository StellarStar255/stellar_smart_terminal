"""Shared, Qt-independent local file persistence.

Publish only complete, flushed files. Failures propagate to the caller; there
is deliberately no fallback that truncates the existing destination.
"""
import errno
import hashlib
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from app_logging import get_logger

logger = get_logger(__name__)
_IS_WINDOWS = os.name == 'nt'


def map_local_path(path, old, new):
    """Map an entry and descendants even if the parent was opened via an alias."""
    if not path:
        return None
    path, old = os.path.normpath(path), os.path.normpath(old)
    key = os.path.normcase(path)
    if key == os.path.normcase(old):
        return new
    prefix = old.rstrip(os.sep) + os.sep
    if key.startswith(os.path.normcase(prefix)):
        return os.path.join(new, path[len(prefix):])
    # The moved entry no longer exists. Only compare its parents, and only
    # when a component matches. Never resolve a symlink at the leaf itself.
    parent, name = os.path.split(old)
    parts = Path(path).parts
    for index, component in enumerate(parts):
        if not index or os.path.normcase(component) != os.path.normcase(name):
            continue
        try:
            if os.path.samefile(parent, os.path.join(*parts[:index])):
                return os.path.join(new, *parts[index + 1:])
        except OSError:
            continue
    return None


def _replace_file(source, target):
    """Allow brief Windows sharing violations without truncating the old file.

    Readers and antivirus scanners can momentarily deny replacement. Retry only
    Windows access/sharing/lock errors; disk-full and other failures propagate.
    """
    for attempt in range(6):
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            if (not _IS_WINDOWS or getattr(exc, 'winerror', None) not in (5, 32, 33)
                    or attempt == 5):
                raise
            time.sleep(0.01 * (2 ** attempt))



def publish_new_entry(source, target, *, directory=False):
    """Publish a complete staged file or directory under a new name.

    Source and target share a filesystem. The caller owns the staging directory
    and removes it after publication, including the source link when applicable.
    """
    if not directory and os.name != 'nt':
        try:
            os.link(source, target)
            return
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EOPNOTSUPP):
                raise
    rename_new_entry(source, target)


def rename_new_entry(source, target):
    """Move an entry to a vacant name, preferring native exclusive rename."""
    if os.name == 'nt':
        os.rename(source, target)  # Windows rename refuses an existing destination.
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(target)
    if sys.platform == 'darwin':
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        result = -1
        ctypes.set_errno(errno.ENOSYS)
    if result == 0:
        return
    code = ctypes.get_errno()
    if code not in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL):
        raise OSError(code, os.strerror(code), target)

    # macOS exFAT supports neither operation. Coordinate our processes on the
    # directory inode and recheck immediately before rename. Other programs
    # that ignore the advisory lock can still race that final check on such volumes.
    import fcntl
    parent = os.open(os.path.dirname(os.path.abspath(target)), os.O_RDONLY)
    try:
        fcntl.flock(parent, fcntl.LOCK_EX)
        try:
            os.lstat(target)
        except FileNotFoundError:
            os.rename(source, target)
        else:
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), target)
    finally:
        os.close(parent)


@contextmanager
def atomic_writer(path, *, binary=False, preserve_mode=False,
                  follow_symlinks=False, prefix='.stellar_', create_only=False, require_existing=False,
                  publish=None):
    """Yield a temporary stream, then atomically replace the destination.

    create_only refuses a newly occupied name. require_existing checks for
    deletion again after flushing the temporary file. An optional publish
    callback can serialize just the final replace with a concurrent deletion.
    The parent directory must exist. New files are private (mkstemp's 0600).
    Editors opt into following symlinks and retaining existing permission bits;
    config/session writers retain private-file semantics. Text streams use UTF-8.
    Replacement failures, including Windows sharing violations, leave the old
    destination intact. This is not a lock against concurrent writers.
    """
    target = os.path.realpath(path) if follow_symlinks else os.path.abspath(path)
    fd, temporary = tempfile.mkstemp(
        dir=os.path.dirname(target), prefix=prefix, suffix='.tmp')
    try:
        stream = os.fdopen(fd, 'wb' if binary else 'w',
                           **({} if binary else {'encoding': 'utf-8'}))
        fd = None  # ownership transferred to stream
        with stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        if preserve_mode:
            try:
                os.chmod(temporary, os.stat(target).st_mode & 0o777)
            except FileNotFoundError:
                pass  # new destination
        if create_only:
            rename_new_entry(temporary, target)
        else:
            if require_existing:
                os.stat(target)
            (publish or _replace_file)(temporary, target)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass  # successful replace, or already removed
        except OSError:
            logger.warning('Could not remove temporary file %s', temporary,
                           exc_info=True)


def file_sha256(path):
    """Hash a file without loading another full copy into memory."""
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(256 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()
