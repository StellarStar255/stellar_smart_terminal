"""Validate the entire exit plan before arming an installer or ending tasks."""
import os
import subprocess
import sys
from pathlib import Path

from PyQt6.QtWidgets import QApplication, QMessageBox

import session_host as host
from session_ui import confirm, deadline, duration, label, managed_backend, tr


def windows(parent):
    from window_host import host_class
    return [w for w in QApplication.topLevelWidgets() if isinstance(w, host_class(parent))]


def inventory(parent):
    tasks = []
    for win in windows(parent):
        for index, group in win.tab_terminals.items():
            for n, term in enumerate(group, 1):
                if term.is_starting():
                    raise ValueError(tr('请等待终端启动完成', 'Wait for terminals to start', 'Démarrage en cours'))
                if term.is_running():
                    title = f'{win.tab_widget.tabText(index)} · {n}'
                    tasks.append((term, term._backend, title))
    return tasks, list(host.sessions())


def signature(plan):
    tasks, sessions = plan
    return (set((id(t), id(b), bool(managed_backend(t))) for t, b, _ in tasks),
            {s['id']: (s.get('attached'), s.get('deadline'), s.get('ttl'), s.get('ending'),
                       s.get('error'), s.get('protocol'), s.get('pid'), s.get('host'), s.get('lease')) for s in sessions})


def describe(plan, compatible, reopen, *, quit_all=False):
    tasks, sessions = plan
    unknown = tr('无法确认后台终端兼容性，请稍后更新。', 'Cannot verify session compatibility. Update later.',
                 'Compatibilité inconnue. Réessayez plus tard.')
    live = {i['id']: i for i in sessions}
    if sessions and not compatible and not quit_all:
        raise ValueError(unknown)
    lines = []
    seen = set()
    stops = tr('将结束', 'Will stop', 'Arrêt')
    for term, backend, title in tasks:
        if isinstance(backend, host.ManagedBackend):
            info = live.get(backend.sid, {})
            if not info.get('attached') or info.get('pid') != backend._child_pid:
                raise ValueError(unknown)
            seen.add(backend.sid)
            if not quit_all and backend.keep:
                action = tr('重新接管', 'Reconnect', 'Reprise') if reopen else duration(info['ttl'])
                lines.append(action + '   ' + label(info))
                continue
        lines.append(stops + '   ' + title)
    for i in sessions:
        if i.get('error') or i.get('ending') or i.get('protocol') != host.PROTOCOL:
            raise ValueError(unknown)
        if i['attached'] and i['id'] not in seen:
            raise ValueError(unknown)
        if not i['attached']:
            lines.append((stops if quit_all else deadline(i)) + '   ' + label(i))
    return lines


def verify_decoder(plan, app_path):
    ids = [item['id'] for item in plan[1]]
    if not ids or sys.platform != 'darwin' or not app_path:
        return
    # The downloader already checks the team identity. Verify again before
    # invoking any code, and only run the fixed entry point in that bundle.
    from app_updater import verify_mac_app_signature
    exe = Path(app_path) / 'Contents' / 'MacOS' / 'StellarSmartTerminal'
    if not exe.is_file() or exe.is_symlink() or verify_mac_app_signature(str(app_path)):
        raise ValueError('Invalid application bundle')
    try:
        check = subprocess.run([str(exe), '--session-probe', *ids], timeout=12,
                               env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1'))
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Terminal compatibility check timed out') from exc
    if check.returncode:
        raise ValueError('Terminal compatibility check failed')


def preflight(parent, compatible, reopen, *, quit_all=False, app_path=None):
    try:
        plan = inventory(parent)
        lines = describe(plan, compatible, reopen, quit_all=quit_all)
        verify_decoder(plan, app_path)
        before = signature(plan)
        if lines:
            action = (tr('结束所有终端并退出？', 'End all terminals and quit?', 'Tout arrêter et quitter ?')
                      if quit_all else tr('确认以下安排并更新？', 'Apply this plan and update?', 'Confirmer la mise à jour ?'))
            if not confirm(parent, action + '\n\n' + '\n'.join(lines)):
                return False
        for window in windows(parent):
            editor = getattr(window, 'editor_area', None)
            if editor is not None and not editor.prompt_save_all():
                return False
            if not window._finish_recording_saves(can_cancel=True):
                return False
        if signature(inventory(parent)) != before:
            raise ValueError(tr('终端状态已变化，请重试。', 'Terminals changed. Try again.', 'État modifié. Réessayez.'))
        return plan
    except (ValueError, OSError) as exc:
        QMessageBox.warning(parent, 'Stellar Terminal', str(exc))
        return False


def tracked_processes(plan):
    import psutil
    tasks, sessions = plan
    ids = {s[k] for s in sessions for k in ('host', 'pid')}
    ids.update(getattr(b, '_child_pid', None) for _, b, _ in tasks)
    tracked = set()
    for pid in ids:
        if not isinstance(pid, int) or pid <= 0:
            continue
        try:
            p = psutil.Process(pid)
            tracked.add(p)
            tracked.update(p.children(recursive=True))
        except psutil.NoSuchProcess:
            continue
    return tracked


def wait_for_shutdown(parent, tracked, sessions):
    import psutil
    import time
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QProgressDialog
    progress = QProgressDialog(tr('正在结束终端…', 'Stopping terminals…', 'Arrêt des terminaux…'),
                               '', 0, 0, parent)
    progress.setCancelButton(None)
    progress.setWindowModality(Qt.WindowModality.ApplicationModal)
    progress.setMinimumDuration(300)
    until = time.monotonic() + 18
    try:
        while True:
            for p in list(tracked):
                try:
                    if not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
                        tracked.remove(p)
                except psutil.NoSuchProcess:
                    tracked.remove(p)
            files = [host.directory() / (s['id'] + '.key') for s in sessions]
            if not tracked and not any(f.exists() for f in files):
                return True
            if time.monotonic() >= until:
                return False
            progress.setValue(0)
            QApplication.processEvents()
            time.sleep(.05)
    finally:
        progress.close()
        progress.deleteLater()


def quit_everything(parent):
    plan = preflight(parent, True, False, quit_all=True)
    if not plan:
        return
    import psutil
    tasks, sessions = plan
    try:
        tracked = tracked_processes(plan)
    except psutil.Error as exc:
        QMessageBox.warning(parent, 'Stellar Terminal', str(exc))
        return
    for info in sessions:
        if not info['attached']:
            try:
                host.request(info['id'], 'end', lease=info.get('lease'))
            except host.ERRORS as exc:
                QMessageBox.warning(parent, 'Stellar Terminal', str(exc))
                return
    from window_host import host_class
    cls = host_class(parent)
    cls._exit_prepared = True
    try:
        cls._write_workspace_snapshot()
        for term, backend, _ in tasks:
            if term._backend is backend:
                term.stop_process()
        try:
            stopped = wait_for_shutdown(parent, tracked, sessions) and not any(inventory(parent))
        except (OSError, ValueError, psutil.Error):
            stopped = False
        if not stopped:
            details = ', '.join(str(pid) for pid in sorted(p.pid for p in tracked))
            QMessageBox.warning(parent, 'Stellar Terminal', tr(
                '仍有进程未确认退出，请检查后台终端。', 'Some processes may still be running. Check background terminals.',
                'Vérifiez les processus restants.') + ('\nPID ' + details if details else ''))
            return
        parent._close_all_windows_as_batch()
    finally:
        cls._exit_prepared = False
