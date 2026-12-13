"""Best-effort, local task detection at close time only."""
import os
import sys

import app_config
from PyQt6.QtWidgets import QMessageBox
from i18n import t


def windows_parents():
    import ctypes as c
    from ctypes import wintypes as w

    class Entry(c.Structure):
        _fields_ = [('size', w.DWORD), ('usage', w.DWORD), ('pid', w.DWORD),
                    ('heap', c.c_size_t), ('module', w.DWORD), ('threads', w.DWORD),
                    ('parent', w.DWORD), ('priority', w.LONG), ('flags', w.DWORD),
                    ('name', w.WCHAR * 260)]

    api = c.WinDLL('kernel32', use_last_error=True)
    api.CreateToolhelp32Snapshot.restype = w.HANDLE
    handle = api.CreateToolhelp32Snapshot(2, 0)
    if handle == w.HANDLE(-1).value:
        return None
    try:
        entry = Entry()
        entry.size = c.sizeof(entry)
        parents = set()
        ok = api.Process32FirstW(w.HANDLE(handle), c.byref(entry))
        while ok:
            parents.add(entry.parent)
            ok = api.Process32NextW(w.HANDLE(handle), c.byref(entry))
        return parents if parents and c.get_last_error() == 18 else None
    finally:
        api.CloseHandle(w.HANDLE(handle))


def process_image(pid):
    """Read the current executable, even after exec replaced the original shell."""
    if sys.platform == 'darwin':
        import ctypes
        path = ctypes.create_string_buffer(4096)
        if ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidpath(pid, path, len(path)) > 0:
            return os.fsdecode(path.value)
    elif sys.platform.startswith('linux'):
        return os.readlink(f'/proc/{pid}/exe')
    return None


def at_risk(term, parents):
    if getattr(term, '_ssh_recovery', None) is not None:
        return True
    starting = term.is_starting()
    if not starting and not term.is_running():
        return False
    if getattr(term, '_preset_pending', False):
        return True
    token = getattr(term, '_process_start_token', None)
    if not token or not token[0]:
        return True
    command = token[0]
    shell = os.path.basename(command[0]).lower().removesuffix('.exe')
    if shell not in {'zsh', 'bash', 'fish', 'sh', 'dash', 'ksh', 'tcsh', 'pwsh', 'powershell', 'cmd', 'nu'}:
        return True
    if any(arg.lower() in ('-c', '-command', '/c', '-file') for arg in command[1:]):
        return True
    if starting:
        # The exec handshake for a new, untouched shell can still be pending
        # when the user immediately closes a split. Protect queued work.
        return bool(len(command) > 1 or token[2] or term._startup_input)
    if getattr(getattr(term, 'screen', None), '_in_alt_screen', False):
        return True
    backend = term._backend
    pid = getattr(backend, '_child_pid', None)
    if sys.platform == 'win32':
        return not pid or parents is None or pid in parents
    try:
        if not pid or os.tcgetpgrp(backend._master_fd) != pid:
            return True
        image = process_image(pid)
        if not image:
            return True
        if os.path.basename(image).lower() == shell:
            return False
        # /bin/sh is commonly a symlink to another shell.
        import shutil
        original = command[0] if os.path.isabs(command[0]) else shutil.which(command[0])
        if sys.platform == 'darwin' and original == '/bin/sh' and os.path.exists('/var/select/sh'):
            original = '/var/select/sh'
        return not original or not os.path.samefile(original, image)
    except (OSError, TypeError, AttributeError):
        return True


def task_count(panes):
    parents = windows_parents() if sys.platform == 'win32' else None
    return sum(at_risk(term, parents) for term in panes)


def confirm_close(window, panes):
    if not panes or not app_config.read_config().get('task_close_guard', True):
        return True
    count = task_count(panes)
    if not count:
        return True
    buttons = QMessageBox.StandardButton
    box = window._make_styled_message_box(QMessageBox.Icon.Warning, t('msg.confirm_close_title'),
                                          t('tasks.count', n=count), buttons.Yes | buttons.Cancel)
    box.setDefaultButton(buttons.Cancel)
    box.setEscapeButton(buttons.Cancel)
    try:
        return box.exec() == buttons.Yes
    finally:
        box.deleteLater()
