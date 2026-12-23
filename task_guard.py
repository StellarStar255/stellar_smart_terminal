"""Best-effort, local task detection at close time only."""
from html import escape
import os
import time
import sys

import app_config
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QMessageBox
from i18n import t
from themes import is_light, waiting_input_color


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
        parents = {}
        ok = api.Process32FirstW(w.HANDLE(handle), c.byref(entry))
        while ok:
            parents.setdefault(entry.parent, []).append((entry.pid, entry.name))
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


def child_processes(pid, parents):
    """Direct children only. Don't read arguments or environment variables."""
    if not pid:
        return []
    if sys.platform == 'win32':
        if isinstance(parents, dict):
            return parents.get(pid, [])
        return [(None, '')] if parents is None or pid in parents else []
    try:
        if sys.platform == 'darwin':
            import ctypes
            lib = ctypes.CDLL('/usr/lib/libproc.dylib')
            entries = (ctypes.c_int * 256)()
            count = lib.proc_listchildpids(pid, entries, ctypes.sizeof(entries))
            children = entries[:max(count, 0)]
        else:
            with open(f'/proc/{pid}/task/{pid}/children', encoding='ascii') as stream:
                children = [int(child) for child in stream.read().split()]
        result = []
        for child in children:
            try:
                name = os.path.basename(process_image(child) or '')
            except OSError:
                continue
            if name:
                result.append((child, name))
        return result
    except (AttributeError, OSError, ValueError):
        return []


def foreground_risk(term):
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
        return not pid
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


def startup_helper(pid, child):
    # Shell init scripts spawn helpers before the first prompt. A separate
    # POSIX process group is already a job, even during that handshake.
    if sys.platform == 'win32':
        return False
    try:
        return os.getpgid(child) == pid
    except OSError:
        return True


def task_info(term, parents, background) -> tuple[str, str] | None:
    """Return executable names and a status key. Never inspect command arguments."""
    foreground = foreground_risk(term)
    if not foreground and (not background or term.is_starting() or not term.is_running()):
        return None
    backend = getattr(term, '_backend', None)
    pid = getattr(backend, '_child_pid', None)
    if not foreground:
        children = child_processes(pid, parents)
        if time.monotonic() < getattr(term, '_shell_initializing_until', 0):
            children = [(child, name) for child, name in children if not startup_helper(pid, child)]
        if not children:
            return None
        state = 'tasks.child' if sys.platform == 'win32' else 'tasks.background'
        names = list(dict.fromkeys(name for _, name in children if name))
        return ', '.join(names[:4]), state
    if getattr(term, '_ssh_recovery', None) is not None:
        return 'SSH', 'status.running' if term._ssh_recovery.connected else 'tasks.pending'
    token = getattr(term, '_process_start_token', None)
    name = os.path.basename(token[0][0]) if token and token[0] else ''
    if term.is_starting() or getattr(term, '_preset_pending', False):
        return name, 'status.starting'
    if pid and sys.platform != 'win32':
        try:
            pgid = os.tcgetpgrp(backend._master_fd)
            name = os.path.basename(process_image(pgid) or name)
        except (OSError, TypeError, AttributeError):
            pass
    return name, 'status.running'


def at_risk(term, parents, background=True):
    return task_info(term, parents, background) is not None


def task_lines(panes):
    parents = windows_parents() if sys.platform == 'win32' else None
    background = app_config.read_config().get('background_task_guard', True)
    lines = []
    for term in panes:
        info = task_info(term, parents, background)
        if info is None:
            continue
        window = getattr(term, '_owner_window', None)
        project = tab = pane = ''
        if window is not None:
            idx = window._find_tab_of_terminal(term)
            if idx is not None:
                group = window.tab_terminals[idx]
                folder = os.path.basename(getattr(window, 'tab_cwds', {}).get(idx) or '')
                project = window._custom_window_title or folder
                tab = window.tab_widget.tabText(idx)
                page = window.tab_widget.widget(idx) if hasattr(window.tab_widget, 'widget') else None
                if folder and folder == project and not getattr(page, '_custom_tab_name', None):
                    tab = tab.removesuffix('-' + folder)
                if tab == project:
                    tab = ''
                if len(group) > 1:
                    pane = term.get_split_label() or f'#{group.index(term) + 1}'
        name, status = info
        if name and (tab.casefold() == name.casefold() or tab.casefold().startswith(name.casefold() + ' ')):
            name = ''
        task = ' · '.join(filter(None, (tab, name)))
        lines.append((project, task, pane, status))
    return lines


def task_message(lines, message=''):
    if not lines:
        return message
    summary = t('tasks.one') if len(lines) == 1 else t('tasks.count', n=len(lines))
    return '\n'.join(filter(None, (message, summary)))


def show_details(box, lines, theme):
    box.setTextFormat(Qt.TextFormat.PlainText)
    light = is_light(theme)
    background = '#6b21a8' if light else '#c4b5fd'
    colors = {
        'status.running': '#166534' if light else '#4ade80',
        'status.starting': '#92400e' if light else '#fbbf24',
        'tasks.pending': waiting_input_color(theme),
        'tasks.background': background,
        'tasks.child': background,
    }
    labels = ('tasks.project', 'tasks.task', 'tasks.pane')
    tables = []
    for *fields, status in lines:
        rows = ''.join(
            f'<tr><td width="25%">{escape(t(key))}</td><td><b style="white-space:pre-wrap">{escape(value)}</b></td></tr>'
            for key, value in zip(labels, fields) if value)
        value = escape(t(status))
        if status in colors:
            value = f'<span style="color:{colors[status]}">●&nbsp; {value}</span>'
        rows += f'<tr><td width="25%">{escape(t("transfer.col_status"))}</td><td><b>{value}</b></td></tr>'
        # Leave room for Qt document margins when the vertical scrollbar appears.
        tables.append(f'<table cellspacing="4" width="97%">{rows}</table>')
    box.task_html = '<hr>'.join(tables)


def confirm_close(window, panes, *, split=False):
    from session_ui import confirm_managed_close, managed_backend
    if any(managed_backend(term) for term in panes):
        return confirm_managed_close(window, panes)
    if not panes or not app_config.read_config().get('task_close_guard', True):
        return True
    lines = task_lines(panes)
    if not lines:
        return True
    buttons = QMessageBox.StandardButton
    action = t('pane.close' if split else 'tab.close')
    heading = t('notice.close_pane' if split else 'notice.close_tab')
    box = window._make_styled_message_box(QMessageBox.Icon.Warning, heading,
                                          task_message(lines), buttons.Yes | buttons.Cancel)
    box.action(action, danger=True)
    show_details(box, lines, window.THEMES[window.current_theme])
    box.setDefaultButton(buttons.Cancel)
    box.setEscapeButton(buttons.Cancel)
    try:
        return box.exec() == buttons.Yes
    finally:
        box.deleteLater()
